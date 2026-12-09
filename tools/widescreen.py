"""Static adaptation of Hr0ffT's MIT W3TrueWidescreen 1.26a hooks.

Only a hash-verified Game.dll is transformed. Game bytes remain untouched.
See vendor/w3truewidescreen/provenance.json for the pinned upstream revision.
"""
import re

VERSION = 3
GAME_HASH = '6d21bd9a0f9fbc8446f455c9e89ac994fed68174426fe608fcb9baefd4dec53c'
WIDTH_SITES = (0x4c648a, 0x4c64b4, 0x4c64ea, 0x4c6514, 0x4c6546,
               0x33ce33, 0x55d9fd, 0x57136a)
# Upstream also patches 0x4c6586 in an unused conversion entry which is not
# reachable/discovered in the pinned static build. All lifted sites are checked.
HOOKS = {0x606770:'point', 0x6067f0:'all', 0x6061b0:'absolute', 0x7b66f0:'perspective',
         0x6058f0:'resolve', 0x60ea80:'clock'}
EXPECTED = len(WIDTH_SITES) + 1 + len(HOOKS)
PROTOTYPES = '''
extern double wc3_wide_width(void);
extern void wc3_wide_point(CPU *c);
extern void wc3_wide_absolute(CPU *c);
extern int wc3_wide_all(CPU *c);
extern float wc3_wide_perspective_begin(CPU *c);
extern void wc3_wide_perspective_end(uint32_t out, float aspect);
typedef struct { uint32_t frame, point[9]; float width, x[9]; } WideLayout;
extern void wc3_wide_resolve_begin(CPU *c, WideLayout *saved);
extern void wc3_wide_resolve_end(const WideLayout *saved);
extern int wc3_wide_clock_begin(CPU *c);
extern void wc3_wide_clock_end(CPU *c, int active);
'''

def transform(text, base):
    count = 0
    # Only the eight lifted operands from upstream's widthSites table, and the
    # orthographic right edge. The shared 0.8 constants have other uses too.
    for site, operand, replacement in [
        *((rva-2, f'MRF64(0x{base+0x8768b0:x}u)', 'wc3_wide_width()') for rva in WIDTH_SITES),
        (0x7ae566, f'MRF32(0x{base+0x93a8e8:x}u)', '(float)wc3_wide_width()'),
    ]:
        pattern = re.compile(rf'(/\* {base+site:08x}  [^\n]*\*/\n)([^\n]*)')
        def width(match):
            nonlocal count
            line = match[2]
            if operand not in line:
                raise ValueError(f'Widescreen width operand mismatch at {base+site:08x}')
            count += 1
            return match[1] + line.replace(operand, replacement)
        text = pattern.sub(width, text)
    for rva, kind in HOOKS.items():
        address = f'{base+rva:08x}'
        pattern = re.compile(rf'^void sub_{address}\(CPU \*restrict c\) \{{.*?^[ \t]*\}}', re.M|re.S)
        def wrap(match):
            nonlocal count
            count += 1
            original = match[0].replace(f'void sub_{address}(', f'static void wide_original_{address}(', 1)
            before, after = '', ''
            if kind == 'all': before = 'if (wc3_wide_all(c)) return;'
            elif kind == 'resolve':
                before = 'WideLayout saved; wc3_wide_resolve_begin(c, &saved);'
                after = 'wc3_wide_resolve_end(&saved);'
            elif kind == 'clock':
                before = 'int active = wc3_wide_clock_begin(c);'
                after = 'wc3_wide_clock_end(c, active);'
            elif kind == 'perspective':
                before = 'uint32_t out = c->ecx; float aspect = wc3_wide_perspective_begin(c);'
                after = 'wc3_wide_perspective_end(out, aspect);'
            else: before = f'wc3_wide_{kind}(c);'
            return (original + f'\nvoid sub_{address}(CPU *restrict c) {{\n    {before}\n'
                    f'    wide_original_{address}(c); TAIL_RESUME(c);\n    {after}\n}}')
        text = pattern.sub(wrap, text)
    if count:
        # This pass runs after register localization, before compat lowering.
        text = '#include "cpu.h"\n' + PROTOTYPES + text
    return text, count
