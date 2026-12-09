import test from 'node:test';
import assert from 'node:assert/strict';
import {Worker} from 'node:worker_threads';
import {PCMPlayer} from '../web/runtime/audio.mjs';
import {WorkerAudio,AudioDispatcher} from '../web/runtime/audio-bridge.mjs';

class AudioContext {
  constructor(){this.state='running';this.currentTime=0;this.destination={};}
  createBuffer(channels,length,sampleRate){const data=Array.from({length:channels},()=>new Float32Array(length));return{duration:length/sampleRate,getChannelData:i=>data[i]};}
  createBufferSource(){return{connect(){},disconnect(){},start(){},stop(){}};}
  createGain(){return{gain:{value:1,setValueAtTime(v){this.value=v;}},connect(){},disconnect(){}};}
}

test('audio RPC waits for main PCMPlayer and preserves loop/pause/stop state across threads',async()=>{
  const context=new AudioContext(),player=new PCMPlayer({context}),dispatcher=new AudioDispatcher(player);
  const moduleUrl=new URL('../web/runtime/audio-bridge.mjs',import.meta.url).href;
  const script=`
    const {parentPort,workerData}=require('node:worker_threads');
    (async()=>{
      const {WorkerAudio}=await import(workerData.moduleUrl);
      const audio=new WorkerAudio({post:(m,t)=>parentPort.postMessage(m,t),trace:()=>[{name:'mss32.dll!_AIL_sample_status@4',returnAddress:1234}]});
      const original=new Uint8Array(8000).fill(128);
      const buffer=audio.createBuffer({data:original,format:'u8',channels:1,sampleRate:8000});
      const voice=audio.play(buffer,{loop:true,offset:.25});
      const first=audio.getPosition(voice),paused=audio.pause(voice),pauseState=audio.getState(voice);
      audio.resume(voice);const second=audio.getPosition(voice);audio.stop(voice);
      const stoppedPosition=audio.getPosition(voice),stoppedState=audio.getState(voice);
      audio.deleteBuffer(buffer);const afterDelete=audio.getState(voice);audio.releaseVoice(voice);
      let missing,invalid;
      try{audio.getState(voice);}catch(error){missing={message:error.message,details:error.details};}
      try{audio.createBuffer({data:new Uint8Array(3),format:'s16le',channels:2,sampleRate:8000});}catch(error){invalid={message:error.message,details:error.details};}
      parentPort.postMessage({type:'result',first,paused,pauseState,second,stoppedPosition,stoppedState,afterDelete,missing,invalid,originalLength:original.byteLength});
    })().catch(error=>parentPort.postMessage({type:'failure',message:error.stack}));
  `;
  const worker=new Worker(script,{eval:true,workerData:{moduleUrl}});let positionQueries=0;
  const result=await new Promise((resolve,reject)=>{
    worker.on('error',reject);
    worker.on('message',message=>{
      if(message.type==='audio'){
        if(message.method==='getPosition'){positionQueries++;if(positionQueries===1)context.currentTime=2.5;else if(positionQueries===2)context.currentTime=5.5;}
        if(message.method==='resume')context.currentTime=5;
        dispatcher.handle(message);
      }else if(message.type==='failure')reject(new Error(message.message));
      else if(message.type==='result')resolve(message);
    });
  });
  await worker.terminate();
  assert.equal(result.first,.75);assert.equal(result.paused,.75);assert.equal(result.pauseState,'paused');assert.equal(result.second,.25);
  assert.equal(result.stoppedPosition,0);assert.equal(result.stoppedState,'stopped');assert.equal(result.afterDelete,'stopped');assert.equal(result.originalLength,8000);
  assert.match(result.missing.message,/unknown remote voice/);assert.equal(result.missing.details.operation,'getState');assert.equal(result.missing.details.guestTrace[0].returnAddress,1234);
  assert.match(result.invalid.message,/complete nonempty sample frames/);assert.equal(result.invalid.details.operation,'createBuffer');
  assert.equal(dispatcher.voices.size,0);assert.equal(dispatcher.buffers.size,0);assert.equal(player.voices.size,0);assert.equal(player.buffers.size,0);
  await dispatcher.destroy();
});

test('timed out RPC retires its mailbox; late replies cannot corrupt later commands',()=>{
  let message;const proxy=new WorkerAudio({post:value=>message=value,wait:()=> 'timed-out',timeout:1,trace:()=>[{name:'audio-call'}]});
  assert.throws(()=>proxy.createBuffer({data:new Uint8Array([128]),format:'u8',channels:1,sampleRate:8000}),error=>{
    assert.match(error.message,/timed out/);assert.equal(error.details.operation,'createBuffer');assert.equal(error.details.guestTrace[0].name,'audio-call');return true;
  });
  const dispatcher=new AudioDispatcher({createBuffer(){assert.fail('cancelled request must not allocate audio');}});
  assert.deepEqual(dispatcher.handle(message),{ok:false,cancelled:true});
  const old=message;
  const working=new AudioDispatcher(new PCMPlayer({context:new AudioContext()}));
  proxy.post=message=>{
    assert.notEqual(message.control,old.control);
    assert.deepEqual(dispatcher.handle(old),{ok:false,cancelled:true});
    working.handle(message);
  };
  const buffer=proxy.createBuffer({data:new Uint8Array([128]),format:'u8',channels:1,sampleRate:8000});
  const voice=proxy.play(buffer);assert.equal(proxy.getState(voice),'playing');
  proxy.releaseVoice(voice);proxy.deleteBuffer(buffer);
});

test('main-thread WebAudio failure is acknowledged before a voice is returned',()=>{
  const context=new AudioContext(),player=new PCMPlayer({context}),dispatcher=new AudioDispatcher(player);
  const proxy=new WorkerAudio({post:message=>dispatcher.handle(message)});
  const buffer=proxy.createBuffer({data:new Uint8Array([128]),format:'u8',channels:1,sampleRate:8000});
  context.state='closed';
  assert.throws(()=>proxy.play(buffer),error=>{assert.match(error.message,/closed/);assert.equal(error.details.operation,'play');return true;});
  assert.equal(proxy.voices.size,0);assert.equal(dispatcher.voices.size,0);proxy.deleteBuffer(buffer);
});

test('a long decode does not stop the worker: other audio requests are answered meanwhile',async()=>{
  const context=new AudioContext();let finish;
  context.decodeAudioData=()=>new Promise(resolve=>{finish=()=>resolve({length:44100,duration:1,numberOfChannels:2,sampleRate:44100});});
  const player=new PCMPlayer({context}),dispatcher=new AudioDispatcher(player);
  const audio=new WorkerAudio({post:message=>dispatcher.handle(message)});
  const decoding=audio.createEncodedBufferAsync(new Uint8Array([1,2,3]));
  const effect=audio.createBuffer({data:new Uint8Array(8000).fill(128),format:'u8',channels:1,sampleRate:8000});
  assert.ok(effect>0,'a sound effect while the track decodes');
  finish();
  const track=await decoding;
  assert.equal(audio.bufferInfo(track,'duration'),1);assert.equal(audio.bufferInfo(track,'numberOfChannels'),2);
  context.decodeAudioData=()=>Promise.reject(new Error('Unable to decode audio data'));
  await assert.rejects(audio.createEncodedBufferAsync(new Uint8Array([9])),/createEncodedBuffer: Unable to decode audio data$/);
  assert.ok(audio.play(effect)>0,'one failed decode leaves the bridge working');
  await dispatcher.destroy();
});

test('phone interruption allows voices to queue and resume on the AudioContext clock',async()=>{
  for(const state of ['interrupted','suspended']){
    const context=new AudioContext(),player=new PCMPlayer({context}),dispatcher=new AudioDispatcher(player);
    const proxy=new WorkerAudio({post:m=>dispatcher.handle(m)});
    const buffer=proxy.createBuffer({data:new Uint8Array(8000).fill(128),format:'u8',channels:1,sampleRate:8000});
    context.currentTime=12;context.state=state;
    const voice=proxy.play(buffer,{loop:true,offset:.25});
    assert.equal(proxy.getState(voice),'playing');assert.equal(proxy.getPosition(voice),.25);
    context.resume=()=>Promise.reject(Error('another gesture needed'));
    player.resumeContext();await new Promise(resolve=>setImmediate(resolve));
    assert.equal(proxy.getPosition(voice),.25,'a denied resume must neither crash nor advance playback');
    context.resume=async()=>{context.state='running';};player.resumeContext();
    context.currentTime=12.5;assert.equal(proxy.getPosition(voice),.75);
    proxy.releaseVoice(voice);proxy.deleteBuffer(buffer);await dispatcher.destroy();
  }
});

test('timeout during WebAudio allocation frees the unacknowledged voice',()=>{
  const player=new PCMPlayer({context:new AudioContext()}),dispatcher=new AudioDispatcher(player);
  const buffer=player.createBuffer({data:new Uint8Array([128]),format:'u8',channels:1,sampleRate:8000});dispatcher.buffers.set(1,buffer);
  const control=new SharedArrayBuffer(4112),play=player.play.bind(player);
  player.play=(...args)=>{const result=play(...args);Atomics.store(new Int32Array(control,0,1),0,-2);return result;};
  assert.deepEqual(dispatcher.handle({method:'play',id:1,bufferId:1,control}),{ok:false,cancelled:true});
  assert.equal(dispatcher.voices.size,0);assert.equal(player.voices.size,0);
  player.deleteBuffer(buffer);
});
