#include "runtime.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
uint8_t *g_mem; uint64_t g_mem_size;
_Noreturn void wc3_mem_fault(uint32_t p) { fprintf(stderr,"bad address %x\n",p);abort(); }
extern void wc3_widescreen_configure(uint32_t,uint32_t,uint32_t,uint32_t);
extern double wc3_wide_width(void);
extern void wc3_wide_point(CPU*);
extern void wc3_wide_absolute(CPU*);
extern int wc3_wide_all(CPU*);
extern float wc3_wide_perspective_begin(CPU*);
extern void wc3_wide_perspective_end(uint32_t,float);
typedef struct { uint32_t frame, point[9]; float width,x[9]; } WideLayout;
extern void wc3_wide_resolve_begin(CPU*,WideLayout*);
extern void wc3_wide_resolve_end(const WideLayout*);
extern int wc3_wide_clock_begin(CPU*);
extern void wc3_wide_clock_end(CPU*,int);
static int calls; static uint32_t arguments[8][6],targets[8],frames[8];
uint32_t wc3_call_context(CPU*c,uint32_t addr,uint32_t n,const uint32_t*args) {
    assert(calls<8);targets[calls]=addr;frames[calls]=c->ecx;
    for(uint32_t i=0;i<n;i++)arguments[calls][i]=args[i];
    calls++;return 123;
}
static void near(float x,float y) { assert(fabsf(x-y)<0.00001f); }
static void point(uint32_t frame,unsigned index,uint32_t p,uint32_t parent,float x,uint32_t base) {
    MR32(frame+8+index*4)=p;MR32(p)=base+0x97076c;MR32(p+4)=parent;MRF32(p+12)=x;
}
int main(void) {
    g_mem_size=0x3000000;g_mem=calloc(1,g_mem_size);assert(g_mem);
    const uint32_t base=0x2000000,root=0x2000,frame=0x3000,world=0x4000,stack=0x9000;
    const uint32_t child=0x5000,clock=0x6000,inventory=0x7000;
    CPU cpu={0},*c=&cpu;c->esp=stack;c->ecx=frame;
    MR32(root-0xb4)=base+0x93631c;MR32(root-0xb4+0x3bc)=world;
    MR32(stack+4)=0;MR32(stack+8)=root;MR32(stack+12)=0;MRF32(stack+16)=.01f;
    MR32(clock)=base+0x93fe38;
    point(frame,0,0xa000,root,.01f,base);MRF32(frame+0x58)=.2f;
    point(child,2,0xa020,frame,-.03f,base);MRF32(child+0x58)=.1f;
    point(world+0xb4,0,0xa040,root,0,base);MRF32(world+0xb4+0x58)=.8f;
    for(unsigned mode=0;mode<3;mode++) {
        const unsigned widths[]={1280,1280,1024},heights[]={720,800,768};
        float k=widths[mode]/(heights[mode]*4.f/3),ui=.8f*k;
        wc3_widescreen_configure(base,widths[mode],heights[mode],0xf1000100);
        near(wc3_wide_width(),ui);
        c->ecx=frame;c->esp=stack;MR32(stack+8)=root;MR32(stack+12)=0;MRF32(stack+16)=.01f;
        wc3_wide_point(c);near(MRF32(stack+16),.01f); /* scaled only when resolving */
        WideLayout a,b;c->ecx=frame;wc3_wide_resolve_begin(c,&a);
        near(MRF32(frame+0x58),.2f*k);near(MRF32(0xa00c),.01f*k);
        c->ecx=child;wc3_wide_resolve_begin(c,&b);
        near(MRF32(child+0x58),.1f*k);near(MRF32(0xa02c),-.03f*k);
        wc3_wide_resolve_end(&b);wc3_wide_resolve_end(&a);
        near(MRF32(frame+0x58),.2f);near(MRF32(0xa00c),.01f);
        near(MRF32(child+0x58),.1f);near(MRF32(0xa02c),-.03f);
        c->ecx=world+0xb4;wc3_wide_resolve_begin(c,&a);assert(!a.frame);
        MR32(stack+4)=6;MR32(stack+12)=6;MRF32(stack+20)=.13f;
        wc3_wide_point(c);near(MRF32(stack+20),.13f);
        MR32(stack+4)=2;MR32(stack+12)=2;MRF32(stack+20)=-.02f;
        wc3_wide_point(c);near(MRF32(stack+20),-.02f);
        c->ecx=child;MR32(stack)=base+0x612520;MR32(stack+8)=frame;MRF32(stack+16)=.1f*k;
        wc3_wide_point(c);near(MRF32(stack+16),.1f); /* no double scaling in button grids */
        /* CEditBox measures actual unstretched glyphs, including proportional
         * strings, insertion in the middle and negative scrolling offsets. */
        const uint32_t text_returns[]={0x614d3a,0x614d88,0x614de4,0x614e2d,0x614e7c};
        const float advances[]={0,.006f,.017f,.109f,-.071f};
        for(unsigned i=0;i<5;i++) for(unsigned j=0;j<5;j++) {
            c->ecx=child;MR32(stack)=base+text_returns[i];MR32(stack+8)=frame;
            MRF32(stack+16)=advances[j];wc3_wide_point(c);
            near(MRF32(stack+16),advances[j]/k);
            MRF32(0xa02c)=MRF32(stack+16);wc3_wide_resolve_begin(c,&b);
            near(MRF32(0xa02c),advances[j]);wc3_wide_resolve_end(&b);
        }
        MRF32(0xa02c)=-.03f;
        /* A menu's text or an ordinary authored HUD offset must stay intact. */
        MR32(stack)=base+0x614d3a;MR32(stack+8)=clock;MRF32(stack+16)=.071f;
        wc3_wide_point(c);near(MRF32(stack+16),.071f);
        MR32(stack)=base+0x123456;MR32(stack+8)=frame;MRF32(stack+16)=.071f;
        wc3_wide_point(c);near(MRF32(stack+16),.071f);
        c->ecx=inventory;MR32(stack)=base+0x37161a;MRF32(stack+8)=.1f;
        wc3_wide_absolute(c);near(MRF32(stack+8),.1f);
        MRF32(inventory+0x58)=.25f;wc3_wide_resolve_begin(c,&a);
        near(MRF32(inventory+0x58),.25f*k);wc3_wide_resolve_end(&a);
        MRF32(stack+8)=widths[mode]/(float)heights[mode];float aspect=wc3_wide_perspective_begin(c);
        if(mode<2) {
            near(aspect,widths[mode]/(float)heights[mode]);near(MRF32(stack+8),4.f/3);
            MRF32(0x8000+20)=2;MRF32(0x8000+36)=0;
            wc3_wide_perspective_end(0x8000,aspect);
            near(MRF32(0x8000),2.f/aspect);near(MRF32(0x8000+20),2);near(MRF32(0x8000+36),0);
        } else assert(aspect==0);
        MRF32(stack+8)=1;assert(wc3_wide_perspective_begin(c)==0);near(MRF32(stack+8),1);
        c->ecx=clock;MR32(stack+8)=root;wc3_wide_point(c);
        wc3_wide_resolve_begin(c,&a);assert(!a.frame); /* 3D clock handled at draw time */
        calls=0;c->ecx=clock-0xb4;c->eax=17;int active=wc3_wide_clock_begin(c);
        wc3_wide_clock_end(c,active);assert(c->eax==17);
        if(mode<2)assert(calls==2 && targets[0]==0xf1000100 && arguments[0][0]==1 && arguments[1][0]==0);
        else assert(calls==0);
    }
    wc3_widescreen_configure(base,1280,720,0);
    c->ecx=frame;c->esp=stack;MR32(stack)=0x12345678;MR32(stack+4)=root;MR32(stack+8)=1;
    calls=0;assert(wc3_wide_all(c));assert(c->esp==stack+12 && c->eip==0x12345678 && c->eax==123);
    assert(calls==3 && targets[0]==base+0x606160 && targets[1]==base+0x606770 && frames[2]==frame);
    float left,right;memcpy(&left,&arguments[1][3],4);memcpy(&right,&arguments[2][3],4);
    near(left,0);near(right,0); /* HUD uses the screen edges */
    wc3_widescreen_configure(base,800,600,0);assert(!wc3_wide_all(c));
    free(g_mem);puts("16:9/16:10 HUD layout, grid input, original world strip, clock and 4:3 pass-through passed");
}
