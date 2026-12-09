// Win32 TLS indices are process-wide; values and last-error belong to a thread.
// The broker and that thread's Worker use the same storage, including while a
// broker import is suspended. No RPC result or last-error value is cached.
export const TLS_CAPACITY=1088;
const STATE_WORDS=1+TLS_CAPACITY*2;
// Storage is a SharedArrayBuffer of its own, or {buffer, offset} inside the
// WebAssembly memory, where native imports (runtime.c) use the same words.
function words(location,length){
  if(location instanceof SharedArrayBuffer){
    if(location.byteLength!==length*4)throw new TypeError('Invalid shared Win32 thread state');
    return new Uint32Array(location);
  }
  const {buffer,offset}=location||{};
  if(!(buffer instanceof SharedArrayBuffer)||!Number.isInteger(offset)||offset<=0||offset%4||offset+length*4>buffer.byteLength)
    throw new TypeError('Invalid shared Win32 thread state');
  return new Uint32Array(buffer,offset,length);
}
// What another worker needs to reach the same words: the buffer, or an offset
// into its own view of the shared WebAssembly memory.
const transferable=location=>location instanceof SharedArrayBuffer?location:{offset:location.offset};
export const THREAD_STATE_WORDS=STATE_WORDS;
const valid=index=>Number.isInteger(index)&&index>=0&&index<TLS_CAPACITY;

export class TlsSlots {
  constructor(location=new SharedArrayBuffer(TLS_CAPACITY*4)){this.words=words(location,TLS_CAPACITY);this.transfer=transferable(location);}
  get buffer(){return this.words.buffer;}
  has(index){return valid(index)&&Atomics.load(this.words,index)!==0;}
  available(){for(let i=0;i<TLS_CAPACITY;i++)if(!this.has(i))return i;return -1;}
  add(index){if(!valid(index))throw new RangeError('Invalid TLS index');Atomics.store(this.words,index,1);}
  delete(index){return valid(index)&&Atomics.exchange(this.words,index,0)!==0;}
}

class ThreadTls {
  constructor(state){this.words=state;}
  has(index){return valid(index)&&Atomics.load(this.words,1+index*2)!==0;}
  get(index){return this.has(index)?Atomics.load(this.words,2+index*2):undefined;}
  set(index,value){
    if(!valid(index))throw new RangeError('Invalid TLS index');
    Atomics.store(this.words,2+index*2,value>>>0);Atomics.store(this.words,1+index*2,1);return this;
  }
  delete(index){
    if(!valid(index))return false;
    const previous=Atomics.exchange(this.words,1+index*2,0);Atomics.store(this.words,2+index*2,0);return !!previous;
  }
}

export function threadContext(id,location=new SharedArrayBuffer(STATE_WORDS*4)){
  const state=words(location,STATE_WORDS);
  return {id,buffer:transferable(location),words:state,tls:new ThreadTls(state),
    get lastError(){return Atomics.load(state,0);},
    set lastError(value){Atomics.store(state,0,value>>>0);}};
}
