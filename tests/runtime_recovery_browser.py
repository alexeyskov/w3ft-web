"""Real WebAudio interruption and lazy border-shader regression, no game data."""
import json
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
SCRIPT="""async()=>{
  const assert=(ok,message)=>{if(!ok)throw Error(message);};
  const {PCMPlayer}=await import('/audio.mjs');
  const player=new PCMPlayer();
  try{
    await player.unlock();await player.context.suspend();
    const b=player.createBuffer({data:new Uint8Array(8000).fill(128),format:'u8',channels:1,sampleRate:8000});
    const v=player.play(b,{loop:true,offset:.25});
    const before=player.getPosition(v);
    await new Promise(r=>setTimeout(r,100));
    assert(player.getPosition(v)===before,'clock advanced during interruption');
    player.resumeContext();
    await new Promise(r=>setTimeout(r,150));
    assert(player.getPosition(v)>before,'queued voice did not resume');
    player.releaseVoice(v);player.deleteBuffer(b);
  }finally{await player.destroy();}
  const {FixedFunctionGL,GL}=await import('/graphics.mjs');
  const canvas=document.querySelector('canvas'),gl=canvas.getContext('webgl2');
  const original=gl.getProgramParameter.bind(gl),link=gl.linkProgram.bind(gl);
  const borders=new WeakSet();let rejectBorder=true,links=0;
  gl.linkProgram=program=>{
    links++;if(gl.getAttachedShaders(program).some(s=>gl.getShaderSource(s).includes('vec4 sampleLevel')))borders.add(program);
    link(program);
  };
  gl.getProgramParameter=(program,p)=>p===gl.LINK_STATUS&&rejectBorder&&borders.has(program)?false:original(program,p);
  const r=new FixedFunctionGL(canvas,{legacyClampToEdge:true,debugChecks:true});
  try{
    assert(links===1&&r.borderProgram===null,'unneeded shader compiled during startup');
    const positions=new Float32Array([-1,-1,0,1,-1,0,0,1,0]);
    r.clearColor(0,0,0,1);r.clear(GL.COLOR_BUFFER_BIT);r.color(1,0,0,1);
    r.drawArrays(GL.TRIANGLES,0,3,{positions});
    const pixel=()=>{const p=new Uint8Array(4);gl.readPixels(32,32,1,1,gl.RGBA,gl.UNSIGNED_BYTE,p);return [...p];};
    assert(pixel().join(',')==='255,0,0,255','native shader did not render');
    r.bindTexture(GL.TEXTURE_2D,1);r.texImage2D(GL.TEXTURE_2D,0,GL.RGBA,1,1,0,GL.RGBA,GL.UNSIGNED_BYTE,new Uint8Array([255,255,255,255]));
    r.texParameteri(GL.TEXTURE_2D,0x2801,GL.NEAREST);r.texParameteri(GL.TEXTURE_2D,0x2800,GL.NEAREST);
    r.texParameteri(GL.TEXTURE_2D,0x2802,GL.CLAMP_TO_BORDER);r.texParameteri(GL.TEXTURE_2D,0x2803,GL.CLAMP_TO_BORDER);
    r.texParameterfv(GL.TEXTURE_2D,0x1004,[0,1,0,1]);r.enable(GL.TEXTURE_2D);r.color(1,1,1,1);r.texCoord(-1,-1);
    let failure;try{r.drawArrays(GL.TRIANGLES,0,3,{positions});}catch(e){failure=e.message;}
    assert(failure?.includes('border sampler'),'real unsupported border must remain explicit');
    rejectBorder=false;r.drawArrays(GL.TRIANGLES,0,3,{positions});
    assert(pixel().join(',')==='0,255,0,255','lazy shader lost true border semantics');
    const after=links;r.drawArrays(GL.TRIANGLES,0,3,{positions});assert(links===after,'border shader recompiled');
    return{audio:'suspend, queue, resume passed',graphics:'native startup with failing border driver; true border preserved',links};
  }finally{r.destroy();}
}"""


def main():
    with sync_playwright() as p:
        for name in ['chromium','webkit','firefox']:
            options={'args':['--use-angle=swiftshader','--enable-unsafe-swiftshader','--autoplay-policy=no-user-gesture-required']} if name=='chromium' else {}
            browser=getattr(p,name).launch(**options)
            try:
                page=browser.new_page()
                def route(request):
                    name=request.request.url.rsplit('/',1)[-1]
                    request.fulfill(content_type='text/javascript' if name.endswith('.mjs') else 'text/html',
                        body=(ROOT/'web/runtime'/name).read_text() if name.endswith('.mjs') else '<button>Start</button><canvas width="64" height="64"></canvas>')
                page.route('http://recovery.test/**',route);page.goto('http://recovery.test/')
                page.evaluate('(run)=>{document.querySelector("button").onclick=()=>{window.pending=eval(run)().then(result=>window.result=result,error=>window.failure=error.stack);};}', '('+SCRIPT+')')
                page.click('button');page.wait_for_function('window.result||window.failure',timeout=30000)
                assert not page.evaluate('window.failure'),page.evaluate('window.failure')
                print(name,json.dumps(page.evaluate('window.result')),flush=True)
            finally: browser.close()


if __name__=='__main__': main()
