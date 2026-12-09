import test from 'node:test';
import assert from 'node:assert/strict';
import {VirtualWinsock} from '../web/runtime/winsock.mjs';
import {HostedGameAnnouncer,decodeStatString,parseGameInfo} from '../web/runtime/lan-games.mjs';

// GHost++ EncodeStatString: a mask byte before every seven bytes; zero bytes
// are incremented and their bit is cleared.
function encodeStatString(data){
  const out=[];
  for(let i=0;i<data.length;i+=7){
    const chunk=data.subarray(i,i+7);let mask=1;
    chunk.forEach((value,j)=>{if(value%2)mask|=1<<(j+1);});
    out.push(mask,...[...chunk].map(value=>value%2?value:value+1));
  }
  return Uint8Array.from(out);
}
const utf8=value=>new TextEncoder().encode(value);
function gameInfo({counter=7,game='Игра (Алексей)',path='Maps\\FrozenThrone\\(2)EchoIsles.w3x',host='Алексей'}={}){
  const stat=new Uint8Array([0x02,0x40,0x49,0x00,0x00,0x74,0x00,0x74,0x00,0x12,0x34,0x56,0x78,...utf8(path),0,...utf8(host),0,0]);
  const body=[0x50,0x58,0x33,0x57,26,0,0,0,counter,0,0,0,1,2,3,4,...utf8(game),0,0,...encodeStatString(stat),0,
    2,0,0,0,9,0,0,0,1,0,0,0,1,0,0,0,5,0,0,0,0xe0,0x17];
  const packet=new Uint8Array(4+body.length);packet.set([0xf7,0x30,packet.length&255,packet.length>>8]);packet.set(body,4);
  return packet;
}

test('the stat string decodes back to the map path and host name',()=>{
  const data=Uint8Array.from([0,1,2,3,4,5,6,7,8,9,0,255,254,0]);
  assert.deepEqual([...decodeStatString(encodeStatString(data))],[...data]);
  assert.deepEqual(parseGameInfo(gameInfo()),{counter:7,game:'Игра (Алексей)',map:'(2)EchoIsles',host:'Алексей'});
  assert.equal(parseGameInfo(gameInfo({path:'Maps\\Download\\Footmen Frenzy.W3X'})).map,'Footmen Frenzy');
  assert.equal(parseGameInfo(gameInfo().subarray(0,30)),null,'a truncated packet is ignored');
});

test('a hosted game is read from Warcraft\'s reply on this computer, once',async()=>{
  const transport=new EventTarget(),sent=[];transport.peerId=3;transport.send=(destination,data)=>sent.push({destination,data});
  const network=new VirtualWinsock(transport),announced=[];
  const announcer=new HostedGameAnnouncer(network,game=>announced.push(game),{delay:1});
  const udp=network.socket('udp');network.bind(udp,{port:6112});network.setsockopt(udp,'SO_BROADCAST',true);
  const create=new Uint8Array([0xf7,0x31,16,0,0x50,0x58,0x33,0x57,26,0,0,0,7,0,0,0]);
  network.sendto(udp,create,{address:'255.255.255.255',port:6112});
  await new Promise(resolve=>setTimeout(resolve,10));
  // Warcraft's UDP socket now holds its own broadcast and a search from its own address.
  const queued=[];for(;;){try{queued.push(network.recvfrom(udp,2048));}catch{break;}}
  const search=queued.find(item=>item.data[1]===0x2f);
  assert.ok(search,'one W3GS_SEARCHGAME arrives');
  assert.deepEqual([...search.data],[0xf7,0x2f,16,0,0x50,0x58,0x33,0x57,26,0,0,0,0,0,0,0]);
  assert.equal(search.address,'10.77.0.3');assert.equal(search.port,6112);
  const before=sent.length;
  network.sendto(udp,gameInfo(),{address:search.address,port:search.port});
  assert.equal(sent.length,before,'the reply to this computer is not sent to the lobby');
  assert.deepEqual(announced,[{game:'Игра (Алексей)',map:'(2)EchoIsles',host:'Алексей'}]);
  network.sendto(udp,gameInfo(),{address:'10.77.0.5',port:6112});
  network.sendto(udp,create,{address:'255.255.255.255',port:6112});
  await new Promise(resolve=>setTimeout(resolve,10));
  assert.equal(announced.length,1,'one announcement per hosted game');
  assert.ok(sent.every(item=>item.data[16+1]!==0x2f),'no search goes to other players');
  announcer.destroy();network.destroy();
});
