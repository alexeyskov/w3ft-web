import test from 'node:test';
import assert from 'node:assert/strict';
import {EncodedStream,bestLag,playStream,stopStream,CHUNK_SECONDS,FADE} from '../web/runtime/audio-stream.mjs';
import {PCMPlayer} from '../web/runtime/audio.mjs';

// MPEG-1 Layer III 44.1 kHz mono frames of 417 bytes; bytes 4-7 carry the frame's number.
const RATE=44100,SPF=1152,FRAME=417;
function mp3(frames){
  const out=new Uint8Array(frames*FRAME),view=new DataView(out.buffer);
  for(let i=0;i<frames;i++){out.set([0xff,0xfb,0x90,0xc0],i*FRAME);view.setUint32(i*FRAME+4,i,true);}
  return out;
}
// A track that is never silent, unless `quiet` covers a sample.
const signal=(length,quiet=()=>false)=>{const s=new Float32Array(length);let x=12345;for(let i=0;i<length;i++){x=(x*1103515245+12345)>>>0;s[i]=quiet(i)?0:(x/2**32-.5)*.8;}return s;};
const buffer=(data,sampleRate=RATE)=>({sampleRate,length:data.length,numberOfChannels:1,duration:data.length/sampleRate,getChannelData:()=>data});
// A browser decoder: output sample j of a run of frames is track sample
// first*SPF + j - DELAY; a run that does not start the track loses its first
// frame (its borrowed bits are missing), as FFmpeg does.
const DELAY=529;
function decoder(track,{dropFirst=true,calls=[]}={}){
  return async bytes=>{
    const view=new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength),first=view.getUint32(4,true),frames=bytes.length/FRAME;
    calls.push(first);
    const skip=dropFirst&&first>0?1:0,out=new Float32Array((frames-skip)*SPF);
    for(let j=0;j<out.length;j++){const t=(first+skip)*SPF+j-DELAY;out[j]=t>=0&&t<track.length?track[t]:0;}
    return buffer(out);
  };
}

// A context that records what is scheduled, and renders it at RATE.
class Param{constructor(value){this.value=value;this.events=[];}setValueAtTime(v,t){this.events.push({type:'set',v,t});}linearRampToValueAtTime(v,t){this.events.push({type:'ramp',v,t});}
  at(t){let value=this.value,last={t:-Infinity,v:this.value};for(const e of this.events){if(e.t>t){if(e.type==='ramp')return last.v+(e.v-last.v)*(t-last.t)/(e.t-last.t);break;}value=e.v;last={t:e.t,v:e.v};}return value;}}
class Context{
  constructor(){this.currentTime=0;this.sampleRate=RATE;this.sources=[];this.destination={};this.state='running';}
  createGain(){return{gain:new Param(1),connect(){},disconnect(){}};}
  createStereoPanner(){return{pan:new Param(0),connect(){},disconnect(){}};}
  createBufferSource(){
    const context=this,gain={};
    const source={playbackRate:{value:1},connect(g){source.gain=g;},disconnect(){},start(when,offset,duration){Object.assign(source,{when,offset,duration});context.sources.push(source);},stop(){source.stopped=true;}};
    return source;
  }
  render(from,to){
    const out=new Float32Array(Math.round((to-from)*RATE));
    for(const s of this.sources){
      if(s.stopped)continue;
      const data=s.buffer.getChannelData(0),start=Math.round(s.when*RATE),offset=Math.round(s.offset*RATE),length=Math.round(s.duration*RATE);
      for(let i=0;i<length;i++){const t=start+i-Math.round(from*RATE);if(t>=0&&t<out.length)out[t]+=data[offset+i]*s.gain.gain.at((start+i)/RATE);}
    }
    return out;
  }
  // Sources whose time has come end, as Web Audio's onended does.
  advance(time){this.currentTime=time;for(const s of [...this.sources])if(!s.ended&&!s.stopped&&s.when+s.duration<=time)s.onended?.();}
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
async function settleAll(){for(let i=0;i<20;i++)await settle();}

test('the lag between two decodes is found where audio sounds, not in silence',()=>{
  const track=signal(40000),earlier=buffer(track.subarray(0,30000)),later=buffer(track.subarray(10000+37));
  assert.equal(bestLag(earlier,later,10000+3000,3000,2304),37);
  const silence=buffer(new Float32Array(30000));
  assert.equal(bestLag(silence,buffer(new Float32Array(20000)),13000,3000,2304),null);
});

test('a track decoded in parts plays every sample once, seamlessly, at its own time',async()=>{
  const frames=Math.round(CHUNK_SECONDS*RATE/SPF)*4+100,track=signal(frames*SPF),calls=[];
  const stream=await EncodedStream.open(mp3(frames),decoder(track,{calls}));
  assert.ok(stream?.isStream);assert.equal(stream.chunkCount,5);assert.equal(stream.duration,frames*SPF/RATE);
  const context=new Context(),voice={buffer:stream,offset:0,playbackRate:1,loop:false,startedAt:0};let ended=false;
  playStream(context,voice,context.createGain(),()=>{ended=true;});
  await settleAll();
  assert.deepEqual(calls.slice(0,2),[0,stream.chunkFrames-12],'one part ahead, decoded with 12 frames of overlap');
  // Each part is decoded once the one before it sounds.
  for(let k=1;k<stream.chunkCount;k++){context.advance(stream.boundary(k)/RATE+.01);await settleAll();}
  assert.equal(calls.length,stream.chunkCount);assert.ok(stream.cache.size<=3,'only the parts around playback stay decoded');
  const out=context.render(0,stream.duration);
  // Output sample t is track sample t - DELAY (the decoder's delay, about 12 ms).
  let worst=0;for(let t=DELAY;t<out.length-SPF;t++)worst=Math.max(worst,Math.abs(out[t]-track[t-DELAY]));
  assert.ok(worst<1e-5,`stitched track differs by ${worst}`);
  context.advance(stream.duration+1);await settleAll();assert.equal(ended,true);
});

test('a quiet seam keeps the measured alignment; loops and resumes keep the clock',async()=>{
  const F=Math.round(CHUNK_SECONDS*RATE/SPF),frames=F*3+40;
  // Silence around the second seam: no lag can be measured there.
  const quiet=i=>Math.abs(i-2*F*SPF)<6*SPF,track=signal(frames*SPF,quiet);
  const stream=await EncodedStream.open(mp3(frames),decoder(track));
  const context=new Context(),voice={buffer:stream,offset:0,playbackRate:1,loop:true,startedAt:0};
  playStream(context,voice,context.createGain(),()=>{});
  for(let lap=0;lap<2;lap++)for(let k=0;k<stream.chunkCount;k++){context.advance(lap*stream.duration+stream.boundary(k)/RATE+.01);await settleAll();}
  const out=context.render(0,2*stream.duration);
  let worst=0;
  for(let t=DELAY;t<out.length-SPF;t++){const lapT=t%stream.length;if(lapT<DELAY+SPF||lapT>stream.length-SPF)continue;worst=Math.max(worst,Math.abs(out[t]-track[lapT-DELAY]));}
  assert.ok(worst<1e-5,`looped track differs by ${worst}`);
  // A run started mid-track (resume, seek) plays from that sample at once.
  const second=new Context();second.currentTime=50;
  const resumed={buffer:stream,offset:20,playbackRate:1,loop:false,startedAt:50};
  const run=playStream(second,resumed,second.createGain(),()=>{});await settleAll();
  const first=second.sources[0],{origin}=await stream.chunk(stream.chunkIndex(20*RATE));
  assert.equal(first.when,50);assert.ok(Math.abs(first.offset*RATE-(20*RATE-origin))<1,'the part starts at the voice offset');
  stopStream(run);assert.ok(second.sources.every(s=>s.stopped));
});

test('PCMPlayer streams music while effects and short tracks are decoded whole',async()=>{
  const F=Math.round(CHUNK_SECONDS*RATE/SPF),frames=F*4,track=signal(frames*SPF),context=new Context();
  context.decodeAudioData=async()=>buffer(new Float32Array(RATE));
  const player=new PCMPlayer({context,streamDecoder:decoder(track)});player.unlocked=true;
  const music=await player.createEncodedBuffer(mp3(frames),{stream:true});
  assert.equal(player.bufferInfo(music,'sampleRate'),RATE);assert.equal(player.bufferInfo(music,'duration'),frames*SPF/RATE);
  const effect=await player.createEncodedBuffer(mp3(frames));assert.equal(player.bufferInfo(effect,'duration'),1,'no stream unless asked');
  const short=await player.createEncodedBuffer(mp3(F),{stream:true});assert.equal(player.bufferInfo(short,'duration'),1,'a short track is decoded whole');
  const voice=player.play(music,{volume:.5});await settleAll();
  assert.equal(player.getState(voice),'playing');
  context.currentTime=10;assert.equal(player.getPosition(voice),10);
  assert.ok(Math.abs(player.pause(voice)-10)<1e-9);assert.ok(context.sources.every(s=>s.stopped),'pause stops every scheduled part');
  context.currentTime=12;player.resume(voice);await settleAll();
  const resumed=context.sources.filter(s=>!s.stopped);assert.equal(resumed[0].when,12);
  player.setPlaybackRate(voice,2);await settleAll();context.currentTime=13;assert.ok(Math.abs(player.getPosition(voice)-12)<1e-9);
  player.releaseVoice(voice);player.deleteBuffer(music);assert.equal(context.sources.filter(s=>!s.stopped).length,0);
  await player.destroy();
});

test('a decoder that resamples or loses whole parts is not streamed',async()=>{
  const frames=Math.round(CHUNK_SECONDS*RATE/SPF)*4,track=signal(frames*SPF);
  const resampling=async bytes=>{const b=await decoder(track)(bytes);return buffer(new Float32Array(b.length),48000);};
  assert.equal(await EncodedStream.open(mp3(frames),resampling),null);
  const lossy=async bytes=>{const b=await decoder(track)(bytes);return buffer(b.getChannelData(0).subarray(0,b.length/2));};
  assert.equal(await EncodedStream.open(mp3(frames),lossy),null);
  assert.equal(FADE,256);
});

test('the audio bridge asks the page to stream only what the worker marks as a stream',async()=>{
  const {WorkerAudio,AudioDispatcher}=await import('../web/runtime/audio-bridge.mjs');
  const seen=[],player={createEncodedBuffer:async(data,options)=>{seen.push(options);return 7;},deleteBuffer(){}};
  const dispatcher=new AudioDispatcher(player),audio=new WorkerAudio({post:message=>{void dispatcher.handle(message);}});
  await audio.createEncodedBufferAsync(new Uint8Array([1,2,3]),{stream:true});
  await audio.createEncodedBufferAsync(new Uint8Array([1,2,3]));
  assert.deepEqual(seen,[{stream:true},{stream:false}]);
});
