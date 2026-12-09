/* Warcraft 1.26a widescreen layout and Hor+ perspective.
 * Adapted from W3TrueWidescreen, Copyright (c) 2026 Hr0ffT, MIT License.
 * Pinned source and full notice: vendor/w3truewidescreen/.
 * Original Windows patching is replaced by hash-checked static C wrappers.
 * StretchedConsole=1, WorldFullHeight=0: full-width HUD, original world strip.
 * Optional movie/FPS/texture replacements from the mod are not installed.
 */
#include "runtime.h"
#include <math.h>
#include <string.h>

static uint32_t game_base;
static double ui_width = 0.8;
static float inset;
static _Thread_local int bypass;
static uint32_t clock_layout, clock_thunk, console_roots[16];
static unsigned console_root_count;
static _Thread_local unsigned clock_depth;
#ifdef __wasm__
__attribute__((export_name("wc3_widescreen_configure")))
#endif
void wc3_widescreen_configure(uint32_t base, uint32_t width, uint32_t height, uint32_t clock) {
    game_base = base;
    ui_width = height && width*3 > height*4 ? 0.6*(double)width/height : 0.8;
    inset = (float)((ui_width-0.8)*0.5);
    clock_thunk=clock; clock_layout=console_root_count=clock_depth=0;
    memset(console_roots,0,sizeof console_roots);
}
double wc3_wide_width(void) { return ui_width; }
static int enabled(void) { return game_base && inset > 0.0001f && !bypass; }
static int readable(uint32_t p, uint32_t n) { return p && (uint64_t)p+n <= g_mem_size; }
static uint32_t vt(uint32_t p) { return readable(p,4) ? MR32(p)-game_base : 0; }
static int ui_root(uint32_t p) {
    if (p<0xb4 || vt(p-0xb4)!=0x93631c) return 0;
    return 1;
}
static int screen_root(uint32_t p) {
    if (!readable(p,4)) return 0;
    uint32_t table=MR32(p);
    return readable(table,8) && MR32(table+4)==game_base+0x60a140;
}
static int keep(uint32_t frame, uint32_t parent, int ui) {
    uint32_t v=vt(frame);
    if (v==0x96e2d0 || v==0x970610) return 1; /* renderer/cursor layers */
    if (!ui) return v!=0x96662c && v!=0x967460; /* loading / score stay 4:3 */
    if (v==0x93f974 || v==0x93c794) return 1; /* heroes / cinematic panel */
    uint32_t object=parent-0xb4;
    if (!readable(object,0x424)) return 0;
    uint32_t world=MR32(object+0x3bc), borders=MR32(object+0x420);
    return (world && (frame==world || frame==world+0xb4)) ||
           (borders && (frame==borders || frame==borders+0xb4));
}
static float shift(uint32_t rel, float x) {
    return rel%3==0 ? x+inset : rel%3==2 ? x-inset : x;
}
static void add_console_root(uint32_t frame) {
    for (unsigned i=0;i<console_root_count && i<16;i++) if(console_roots[i]==frame) return;
    console_roots[console_root_count++%16]=frame;
}
static int console_layout(uint32_t frame, unsigned depth) {
    if (!readable(frame,0x60) || depth>24 || vt(frame)==0x93fe38) return 0;
    for (unsigned i=0;i<console_root_count && i<16;i++) if(console_roots[i]==frame) return 1;
    for (unsigned i=0;i<9;i++) {
        uint32_t point=MR32(frame+8+i*4);
        if (!readable(point,0x14) || vt(point)!=0x97076c) continue;
        uint32_t parent=MR32(point+4);
        if (!parent || parent==frame) continue;
        if (ui_root(parent)) { if(!keep(frame,parent,1)) return 1; }
        else if(console_layout(parent,depth+1)) return 1;
    }
    return 0;
}
/* Resolve uses temporary scaled anchor offsets and width, restoring authored
 * values after recursion. Resolved rectangles drive both drawing and input. */
typedef struct { uint32_t frame, point[9]; float width, x[9]; } WideLayout;
void wc3_wide_resolve_begin(CPU *c, WideLayout *saved) {
    saved->frame=0;
    if (!enabled() || !console_layout(c->ecx,0)) return;
    uint32_t frame=c->ecx; float scale=(float)(ui_width/.8);
    saved->frame=frame; saved->width=MRF32(frame+0x58);
    for(unsigned i=0;i<9;i++) {
        uint32_t p=MR32(frame+8+i*4),type=vt(p);
        unsigned offset=type==0x97076c ? 12 : type==0x970758 ? 4 : 0;
        saved->point[i]=offset && readable(p,0x14) ? p+offset : 0;
        if(saved->point[i]) {
            saved->x[i]=MRF32(saved->point[i]);
            MRF32(saved->point[i])=saved->x[i]*scale;
        }
    }
    MRF32(frame+0x58)=saved->width*scale;
}
void wc3_wide_resolve_end(const WideLayout *saved) {
    if(!saved->frame) return;
    MRF32(saved->frame+0x58)=saved->width;
    for(unsigned i=0;i<9;i++) if(saved->point[i]) MRF32(saved->point[i])=saved->x[i];
}
void wc3_wide_point(CPU *c) {
    if (!enabled()) return;
    uint32_t frame=c->ecx, parent=MR32(c->esp+8), rel=MR32(c->esp+12);
    if(vt(frame)==0x93fe38) clock_layout=frame;
    uint32_t ret=MR32(c->esp)-game_base;
    /* Grid offsets and CEditBox's font-derived offsets are already in screen
     * units. Text stays unstretched: scaling its measured advance again moves
     * the caret/selection away from the glyphs, increasingly with text length.
     * Store these offsets in authored units before Resolve scales the frame. */
    int screen_offset=ret==0x612520 || ret==0x61276c ||
        ret==0x614d3a || ret==0x614d88 || ret==0x614de4 ||
        ret==0x614e2d || ret==0x614e7c;
    if(screen_offset && console_layout(parent,0))
        MRF32(c->esp+16)/=(float)(ui_width/.8);
    int ui=ui_root(parent);
    if (rel<=8 && (ui || screen_root(parent))) {
        if (!ui && !keep(frame,parent,0)) MRF32(c->esp+16)=shift(rel,MRF32(c->esp+16));
    }
}
void wc3_wide_absolute(CPU *c) {
    if (!enabled()) return;
    uint32_t ret=MR32(c->esp)-game_base;
    if (ret==0x37161a) add_console_root(c->ecx); /* inventory's absolute anchor */
}
int wc3_wide_all(CPU *c) {
    if (!enabled()) return 0;
    uint32_t frame=c->ecx, parent=MR32(c->esp+4), flag=MR32(c->esp+8);
    int ui=ui_root(parent);
    if (!(ui || screen_root(parent))) return 0;
    float dx=ui || keep(frame,parent,0)?0.0f:inset, left=dx, right=-dx;
    /* The decorative right menu layer is authored for a 0.8-wide screen. */
    if (MR32(c->esp)-game_base==0x57bb33) left=right=2*inset;
    uint32_t saved_ecx=c->ecx;
    bypass++;
    wc3_call_context(c,game_base+0x606160,0,NULL);
    uint32_t args[6]={0,parent,0,0,0,0};
    memcpy(&args[3],&left,4); c->ecx=frame;
    wc3_call_context(c,game_base+0x606770,6,args);
    args[0]=args[2]=8; args[5]=flag; memcpy(&args[3],&right,4); c->ecx=frame;
    uint32_t result=wc3_call_context(c,game_base+0x606770,6,args);
    bypass--; c->ecx=saved_ecx; c->eax=result;
    POP32(c->eip); c->esp+=8;
    return 1;
}
float wc3_wide_perspective_begin(CPU *c) {
    if (!enabled()) return 0;
    float aspect=MRF32(c->esp+8), original=0;
    if (fabsf(aspect-(float)(ui_width/0.6))<0.004f) original=0.8f/0.6f;
    else if (fabsf(aspect-(float)(ui_width/0.45))<0.004f) original=0.8f/0.45f;
    if (!original) return 0; /* portraits and custom-map cameras keep their shape */
    MRF32(c->esp+8)=original;
    return aspect;
}
void wc3_wide_perspective_end(uint32_t out, float aspect) {
    if (aspect>0 && readable(out,64)) MRF32(out)=MRF32(out+20)/aspect;
}
int wc3_wide_clock_begin(CPU *c) {
    if(!enabled() || !clock_thunk || !clock_layout || c->ecx!=clock_layout-0xb4) return 0;
    if(!clock_depth++) { uint32_t on=1; wc3_call_context(c,clock_thunk,1,&on); }
    return 1;
}
void wc3_wide_clock_end(CPU *c, int active) {
    if(active && !--clock_depth) { uint32_t on=0; wc3_call_context(c,clock_thunk,1,&on); }
}
