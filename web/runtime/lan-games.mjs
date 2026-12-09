// The launcher announces a LAN game its player hosts in the site chat. The
// game name, map and host name are in Warcraft's own W3GS_GAMEINFO, which a
// host sends only in reply to W3GS_SEARCHGAME, that is, when a player opens
// the LAN game list. So when this host broadcasts W3GS_CREATEGAME, one
// SEARCHGAME with the same product and version is delivered to its own UDP
// port, as from this computer; Warcraft's reply to its own address stays on
// this computer (winsock delivers it locally) and is read here. Nothing is
// sent to other players and no packet of the game is changed.
// Packet layouts: GHost++ gameprotocol.cpp (SEND_W3GS_SEARCHGAME,
// RECEIVE_W3GS_GAMEINFO, DecodeStatString)
// https://github.com/dcramer/ghostplusplus/blob/master/ghost/gameprotocol.cpp
const W3GS=0xf7,SEARCHGAME=0x2f,GAMEINFO=0x30,CREATEGAME=0x31,PORT=6112,HEADER=16,MAGIC=0x31535743,UDP=1;
// Warcraft's text is UTF-8; it may cut a long name inside a letter.
const text=bytes=>new TextDecoder('utf-8').decode(bytes).replace(/\uFFFD+$/,'');
const cstring=(bytes,at)=>{const end=bytes.indexOf(0,at);return end<0?null:{value:text(bytes.subarray(at,end)),next:end+1};};

// Every eighth byte holds the low bits of the next seven: a clear bit means
// the byte was incremented to keep the string free of zeros.
export function decodeStatString(encoded){
  const out=[];
  for(let i=0;i<encoded.length;i+=8){
    const mask=encoded[i];
    for(let j=1;j<8&&i+j<encoded.length;j++)out.push(mask&(1<<j)?encoded[i+j]:encoded[i+j]-1);
  }
  return Uint8Array.from(out);
}

// {counter, game, map, host} or null. The map is its file name without the
// folder and extension, as the LAN game list shows it.
export function parseGameInfo(data){
  if(!(data instanceof Uint8Array)||data.length<24||data[0]!==W3GS||data[1]!==GAMEINFO||(data[2]|data[3]<<8)!==data.length)return null;
  const counter=new DataView(data.buffer,data.byteOffset,data.byteLength).getUint32(12,true);
  const name=cstring(data,20);if(!name||name.next+1>=data.length)return null;
  const stat=data.indexOf(0,name.next+1);if(stat<0)return null;
  const decoded=decodeStatString(data.subarray(name.next+1,stat));
  const path=cstring(decoded,13),host=path&&cstring(decoded,path.next);
  if(!path||!host)return null;
  const map=path.value.split(/[\\/]/).pop().replace(/\.w3[mx]$/i,'');
  return {counter,game:name.value,map,host:host.value};
}

export function searchGamePacket(createGame){
  const packet=new Uint8Array(16);
  packet.set([W3GS,SEARCHGAME,16,0]);packet.set(createGame.subarray(4,12),4); // product and version
  return packet;
}

export class HostedGameAnnouncer{
  constructor(network,announce,{delay=250}={}){
    this.network=network;this.announce=announce;this.delay=delay;this.pending=null;this.announced=new Set();this.timer=null;
    this.datagram=event=>{try{this.sent(event.detail);}catch{ /* An announcement must never interrupt the game. */ }};
    network.addEventListener('datagramsent',this.datagram);
  }
  sent({socket,data}){
    if(data?.[0]!==W3GS)return;
    if(data[1]===CREATEGAME&&data.length===16&&socket?.localPort===PORT){
      const counter=new DataView(data.buffer,data.byteOffset,16).getUint32(12,true);
      if(this.announced.has(counter))return;
      this.pending=counter;clearTimeout(this.timer);
      const search=searchGamePacket(data);
      this.timer=setTimeout(()=>{this.timer=null;if(this.pending===counter)this.search(search);},this.delay);
    }else if(data[1]===GAMEINFO&&this.pending!==null){
      const info=parseGameInfo(data);
      if(!info||info.counter!==this.pending)return;
      this.pending=null;this.announced.add(info.counter);
      this.announce({game:info.game,map:info.map,host:info.host});
    }
  }
  // As a W3GS_SEARCHGAME from this computer's own LAN game list.
  search(payload){
    const network=this.network,peer=network.transport?.peerId;
    if(!peer||network.disconnected)return;
    const frame=new Uint8Array(HEADER+payload.length),view=new DataView(frame.buffer);
    view.setUint32(0,MAGIC,true);view.setUint8(4,UDP);view.setUint16(6,PORT,true);view.setUint16(8,PORT,true);
    view.setUint16(10,payload.length,true);frame.set(payload,HEADER);
    network._receive({source:peer,data:frame});
  }
  destroy(){clearTimeout(this.timer);this.network.removeEventListener('datagramsent',this.datagram);}
}
