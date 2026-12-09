#include "runtime.h"
#include <stddef.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>
#include <errno.h>

#ifdef __wasm__
#define EXPORT(name) __attribute__((export_name(#name)))
#define IMPORT(name) __attribute__((import_module("wc3"), import_name(#name)))
#else
#define EXPORT(name)
#define IMPORT(name)
#endif
IMPORT(wc3_host_call) void wc3_host_call(uint32_t, CPU *);
IMPORT(wc3_host_resolve) uint32_t wc3_host_resolve(const char *, const char *, uint32_t);
IMPORT(wc3_host_log) void wc3_host_log(const char *);
IMPORT(wc3_host_fault) void wc3_host_fault(uint32_t, const char *);
IMPORT(wc3_host_now) double wc3_host_now(void);

uint8_t *g_mem;
uint64_t g_mem_size;
static Wc3Loader loader;
static _Atomic uint8_t thread_calls_disabled[WC3_PE_MAX_MODULES];
static uint32_t initialization_order[WC3_PE_MAX_MODULES];
static _Atomic uint32_t initialized_count;
typedef struct Wc3Context Wc3Context;
typedef struct { CPU cpu; Wc3Context *previous_active; } Wc3CallFrame;
/* Win32 thread state beside the guest CPU (web/runtime/thread-state.mjs has
 * the same layout): word 0 is the last error, then a present flag and a value
 * for each TLS index. JS imports and native ones share it through Atomics. */
#define WC3_TLS_CAPACITY 1088u
#define WC3_THREAD_STATE_WORDS (1u + WC3_TLS_CAPACITY * 2u)
struct Wc3Context {
    CPU cpu; /* Must be first: the external context handle is a CPU pointer. */
    uint32_t magic;
    uint32_t last_address, trace[128], trace_index, callback_depth;
    uint64_t dispatches, dispatch_budget;
    char error_text[512];
    Wc3CallFrame frames[128];
    uint32_t thread_id; /* zero until the host publishes the thread state */
    _Atomic uint32_t thread_state[WC3_THREAD_STATE_WORDS];
};
/* Process-wide TLS indices in use (TlsAlloc/TlsFree stay in JS). */
static _Atomic uint32_t tls_slots[WC3_TLS_CAPACITY];
#define CONTEXT_MAGIC 0x57433343u
_Static_assert(offsetof(Wc3Context, cpu) == 0, "Context must preserve CPU pointer ABI");
static Wc3Context main_context = {.magic = CONTEXT_MAGIC, .dispatch_budget = 10000000};
static _Thread_local Wc3Context *active_context;
static _Thread_local char error_text[512]; /* Loader/broker or faults outside a guest call. */
#ifndef WC3_HEAP_BASE
#define WC3_HEAP_BASE 0x30000000u
#endif
#ifndef WC3_HEAP_LIMIT
#define WC3_HEAP_LIMIT 0x50000000u
#endif
#ifndef WC3_MAIN_STACK_TOP
#define WC3_MAIN_STACK_TOP 0x07fff000u
#endif
static _Atomic uint32_t heap_next = WC3_HEAP_BASE;
#if WC3_FIXED_GUEST && WC3_GROWING_GUEST
/* wasi-libc's dlmalloc starts with __heap_base..__heap_end, entirely in the
 * initial runtime arena. Never let its MORECORE allocate inside the guest
 * window after memory.grow: thread stacks, TLS and loader buffers must stay
 * below WC3_GUEST_BASE. Exhaustion is a normal malloc failure. */
void *sbrk(intptr_t increment) {
    if (!increment) return (void *)(uintptr_t)WC3_GUEST_BASE;
    errno = ENOMEM;
    return (void *)-1;
}
static atomic_flag guest_growth_lock = ATOMIC_FLAG_INIT;
static void lock_guest_growth(void) {
    while (atomic_flag_test_and_set_explicit(&guest_growth_lock, memory_order_acquire)) { }
}
static void unlock_guest_growth(void) {
    atomic_flag_clear_explicit(&guest_growth_lock, memory_order_release);
}
/* Called only at allocation/PE-mapping boundaries, never on a lifted load.
 * Grow in 1 MiB steps; maximum is an address-space limit, not committed RAM. */
static int ensure_guest_unlocked(uint32_t end) {
    if (end > g_mem_size) return 0;
    uint64_t target = ((uint64_t)WC3_GUEST_BASE + end + 16u + 0xfffffu) & ~UINT64_C(0xfffff);
    size_t pages = __builtin_wasm_memory_size(0), needed = (size_t)(target / 65536u);
    return needed <= pages || __builtin_wasm_memory_grow(0, needed - pages) != (size_t)-1;
}
int wc3_ensure_guest(uint32_t end) {
    lock_guest_growth();
    int ok = ensure_guest_unlocked(end);
    unlock_guest_growth();
    return ok;
}
#endif
static const uint32_t return_sentinel = 0xfffffffcu;
typedef struct { uint32_t address; guest_fn_t fn; } Entry;
static Entry *entries;
static uint32_t entry_count;
/* The sorted lift table is immutable after the one allowed wc3_init. Native
 * threads can memoize its positive lookups without locks or invalidation.
 * Each secondary WASM instance initializes this zeroed cache in its own TLS;
 * switching guest contexts on that instance does not change the lift table.
 * Set to zero only for an uncached dispatch benchmark. */
#ifndef WC3_DISPATCH_CACHE_BITS
#define WC3_DISPATCH_CACHE_BITS 12
#endif
#if WC3_DISPATCH_CACHE_BITS
_Static_assert(WC3_DISPATCH_CACHE_BITS > 0 && WC3_DISPATCH_CACHE_BITS < 32, "Invalid dispatch cache size");
static _Thread_local Entry function_cache[1u << WC3_DISPATCH_CACHE_BITS];
#endif

static Wc3Context *context_for(CPU *c) {
    Wc3Context *context = (Wc3Context *)c;
    if (!context || context->magic != CONTEXT_MAGIC)
        wc3_cpu_fault(NULL, (uint32_t)(uintptr_t)c, "Invalid native guest context");
    return context;
}

__attribute__((noreturn)) void wc3_cpu_fault(CPU *c, uint32_t address, const char *reason) {
    Wc3Context *context = c ? (Wc3Context *)c : active_context;
    if (context && context->magic != CONTEXT_MAGIC) context = NULL;
    if (c && context) context->last_address = c->eip;
    char *message = context ? context->error_text : error_text;
    snprintf(message, sizeof(error_text), "%s (address=0x%08x, eip=0x%08x)", reason, address,
             context ? context->last_address : 0);
    wc3_host_fault(address, message);
    abort();
}
void unsupported_insn(CPU *c, uint32_t address, const char *mnemonic) {
    wc3_cpu_fault(c, address, mnemonic);
}
void cpuid_shim(CPU *c) {
    uint32_t leaf = c->eax;
    c->eax = c->ebx = c->ecx = c->edx = 0;
    if (!leaf) { c->eax = 1; c->ebx = 0x756e6547; c->edx = 0x49656e69; c->ecx = 0x6c65746e; }
    /* Virtual Pentium: FPU/TSC/CX8/CMOV/MMX/FXSR/SSE/SSE2. No AVX claims. */
    else if (leaf == 1) { c->eax = 0x00000663; c->edx = 0x07808111; }
}
uint64_t rdtsc_shim(void) { return (uint64_t)(wc3_host_now() * 1000000.0); }

static int compare_entry(const void *left, const void *right) {
    uint32_t a = ((const Entry *)left)->address, b = ((const Entry *)right)->address;
    return (a > b) - (a < b);
}
static guest_fn_t find_function(uint32_t address) {
#if WC3_DISPATCH_CACHE_BITS
    Entry *cached = &function_cache[(address * UINT32_C(2654435761)) >> (32 - WC3_DISPATCH_CACHE_BITS)];
    if (cached->fn && cached->address == address) return cached->fn;
#endif
    uint32_t lo = 0, hi = entry_count;
    while (lo < hi) {
        uint32_t mid = lo + (hi - lo) / 2;
        if (entries[mid].address < address) lo = mid + 1;
        else hi = mid;
    }
    if (lo == entry_count || entries[lo].address != address) return NULL;
    guest_fn_t function = entries[lo].fn;
#if WC3_DISPATCH_CACHE_BITS
    if (function) *cached = (Entry){address, function};
#endif
    return function;
}

/* Pure CRT imports execute beside the guest CPU. In particular libm is the
 * same WASI/musl code in every browser, rather than engine-dependent Math.*.
 * IDs are registered by native-imports.mjs; zero retains the JS fallback. */
#define NATIVE_THUNKS 65536u
static _Atomic uint16_t native_imports[NATIVE_THUNKS];
static _Atomic uint32_t native_counts[NATIVE_THUNKS];
EXPORT(wc3_bind_native_import) int wc3_bind_native_import(uint32_t thunk, uint32_t op) {
    if (thunk >= NATIVE_THUNKS || !((op >= 1 && op <= 12) || (op >= 20 && op <= 22) || (op >= 30 && op <= 39) || (op >= 40 && op <= 45))) return 0;
    atomic_store_explicit(&native_imports[thunk], (uint16_t)op, memory_order_release);
    return 1;
}
EXPORT(wc3_native_counts_pointer) uintptr_t wc3_native_counts_pointer(void) { return (uintptr_t)native_counts; }

static uint32_t crt_string_length(uint32_t address) {
    for (uint32_t n = 0; n < 16u * 1024u * 1024u; ) {
        uint32_t span = 4096u - ((address + n) & 4095u);
        if (span > 16u * 1024u * 1024u - n) span = 16u * 1024u * 1024u - n;
        const uint8_t *p = wc3_mem_check(address + n, span);
        const uint8_t *end = memchr(p, 0, span);
        if (end) return n + (uint32_t)(end - p);
        n += span;
    }
    wc3_cpu_fault(NULL, address, "Unterminated CRT string");
}
static int crt_compare(uint32_t a, uint32_t b, uint32_t count, int fold) {
    for (uint32_t n = 0; n < count; ) {
        uint32_t span = 4096u - ((a + n) & 4095u), right = 4096u - ((b + n) & 4095u);
        if (right < span) span = right;
        if (count - n < span) span = count - n;
        const uint8_t *x = wc3_mem_check(a + n, span), *y = wc3_mem_check(b + n, span);
        for (uint32_t j = 0; j < span; j++) {
            uint8_t xv = x[j], yv = y[j];
            if (fold) { if (xv >= 'A' && xv <= 'Z') xv += 'a'-'A'; if (yv >= 'A' && yv <= 'Z') yv += 'a'-'A'; }
            if (xv != yv) return (int)xv - yv;
            if (!xv) return 0;
        }
        n += span;
    }
    return 0;
}
/* Stable index mergesort matches the former JS stable sort, including equal
 * keys. Comparators see original guest addresses until sorting completes.
 * They re-enter the same CPU in C, without a WASM -> JS -> WASM round trip. */
static int crt_sort(CPU *c, uint32_t base, uint32_t count, uint32_t width, uint32_t compare) {
    uint64_t size = (uint64_t)count * width;
    if (!width || size > 32u * 1024u * 1024u) wc3_cpu_fault(c, base, "qsort bounds");
    uint8_t *data = wc3_mem_check(base, (size_t)size);
    if (count < 2) return 1;
    uint32_t *indices = malloc((size_t)count * 2 * sizeof(uint32_t));
    uint8_t *sorted = malloc((size_t)size);
    /* Guest data can be much larger than the fixed native arena once thread
     * stacks/TLS occupy it. Let the existing JS implementation use its own
     * scratch memory instead. No comparator or CPU/data mutation has happened
     * yet, and partial allocations are returned before the fallback runs. */
    if (!indices || !sorted) { free(indices); free(sorted); return 0; }
    uint32_t *from = indices, *to = indices + count;
    for (uint32_t i = 0; i < count; i++) from[i] = i;
    for (uint32_t run = 1; run < count; run *= 2) {
        for (uint32_t start = 0; start < count; start += 2 * run) {
            uint32_t middle = start + run < count ? start + run : count;
            uint32_t end = middle + run < count ? middle + run : count;
            uint32_t a = start, b = middle, out = start;
            while (a < middle && b < end) {
                uint32_t args[] = {base + from[a] * width, base + from[b] * width};
                int32_t order = (int32_t)wc3_call_context(c, compare, 2, args);
                to[out++] = order <= 0 ? from[a++] : from[b++];
            }
            while (a < middle) to[out++] = from[a++];
            while (b < end) to[out++] = from[b++];
        }
        uint32_t *swap = from; from = to; to = swap;
    }
    for (uint32_t i = 0; i < count; i++) memcpy(sorted + i * width, data + from[i] * width, width);
    memcpy(data, sorted, (size_t)size); free(sorted); free(indices);
    return 1;
}
EXPORT(wc3_tls_slots_pointer) uintptr_t wc3_tls_slots_pointer(void) { return (uintptr_t)tls_slots; }
/* The host publishes a thread's state once it has a thread ID; native TLS,
 * last-error and critical-section imports run for that CPU from then on. */
EXPORT(wc3_context_thread_state) uintptr_t wc3_context_thread_state(CPU *c, uint32_t id) {
    Wc3Context *context = context_for(c);
    if (id) context->thread_id = id;
    return (uintptr_t)context->thread_state;
}
/* Storm's allocator and Warcraft's handle tables call these hundreds of
 * millions of times in a long game: TLS and last error, and critical sections
 * that no other thread holds. Each is the JS implementation's exact effect on
 * the shared state (kernel.mjs, thread-services.mjs). A contended or
 * unaligned section, or an unowned leave, returns 0: the JS import handles it
 * (waiting, broker-owned sections, the fault). All are stdcall. */
static int native_kernel(uint16_t op, uint32_t id, CPU *c) {
    Wc3Context *context = (Wc3Context *)c;
    if (context->magic != CONTEXT_MAGIC || !context->thread_id) return 0;
    _Atomic uint32_t *state = context->thread_state;
    uint32_t esp = c->esp, returned, args[2] = {0, 0}, result = 0;
    unsigned argc = op == 42 ? 0 : op == 41 ? 2 : 1;
    memcpy(&returned, wc3_mem_check(esp, 4), 4);
    if (argc) memcpy(args, wc3_mem_check(esp + 4, argc * 4), argc * 4);
    switch (op) {
    case 40: /* TlsGetValue */
        if (args[0] < WC3_TLS_CAPACITY && atomic_load(&tls_slots[args[0]])) {
            atomic_store(&state[0], 0);
            result = atomic_load(&state[1 + args[0] * 2]) ? atomic_load(&state[2 + args[0] * 2]) : 0;
        } else atomic_store(&state[0], 87);
        break;
    case 41: /* TlsSetValue */
        if (args[0] < WC3_TLS_CAPACITY && atomic_load(&tls_slots[args[0]])) {
            atomic_store(&state[2 + args[0] * 2], args[1]); atomic_store(&state[1 + args[0] * 2], 1); result = 1;
        } else atomic_store(&state[0], 87);
        break;
    case 42: result = atomic_load(&state[0]); break; /* GetLastError */
    case 43: atomic_store(&state[0], args[0]); break; /* SetLastError */
    case 44: { /* EnterCriticalSection: LockCount, RecursionCount, OwningThread, waiters at words 1-4 */
        if (args[0] & 3) return 0;
        int32_t *words = (int32_t *)wc3_mem_check(args[0], 24), owner = 0, recursion;
        if (__atomic_compare_exchange_n(&words[3], &owner, (int32_t)context->thread_id, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)) recursion = 1;
        else if ((uint32_t)owner == context->thread_id) recursion = __atomic_load_n(&words[2], __ATOMIC_SEQ_CST) + 1;
        else return 0;
        __atomic_store_n(&words[2], recursion, __ATOMIC_SEQ_CST);
        __atomic_store_n(&words[1], recursion - 1 + __atomic_load_n(&words[4], __ATOMIC_SEQ_CST), __ATOMIC_SEQ_CST);
        break;
    }
    case 45: { /* LeaveCriticalSection */
        if (args[0] & 3) return 0;
        int32_t *words = (int32_t *)wc3_mem_check(args[0], 24), recursion = __atomic_load_n(&words[2], __ATOMIC_SEQ_CST);
        if ((uint32_t)__atomic_load_n(&words[3], __ATOMIC_SEQ_CST) != context->thread_id || recursion < 1) return 0;
        __atomic_store_n(&words[2], recursion - 1, __ATOMIC_SEQ_CST);
        __atomic_store_n(&words[1], recursion - 2 + __atomic_load_n(&words[4], __ATOMIC_SEQ_CST), __ATOMIC_SEQ_CST);
        if (recursion == 1) {
            __atomic_store_n(&words[3], 0, __ATOMIC_SEQ_CST);
            if (__atomic_load_n(&words[4], __ATOMIC_SEQ_CST)) __builtin_wasm_memory_atomic_notify(&words[3], UINT32_MAX);
        }
        break;
    }
    default: return 0;
    }
    atomic_fetch_add_explicit(&native_counts[id], 1, memory_order_relaxed);
    c->eax = result; c->eip = returned; c->esp = esp + 4 + argc * 4;
    return 1;
}
static int native_import(uint32_t id, CPU *c) {
    if (id >= NATIVE_THUNKS) return 0;
    uint16_t op = atomic_load_explicit(&native_imports[id], memory_order_acquire);
    if (!op) return 0;
    if (op >= 40) return native_kernel(op, id, c);
    uint32_t esp = c->esp, result = 0, returned;
    memcpy(&returned, wc3_mem_check(esp, 4), 4);
    if (op != 37) atomic_fetch_add_explicit(&native_counts[id], 1, memory_order_relaxed);
    if (op <= 12) {
        double x = ST(0), y;
        switch (op) {
        case 1: y = sqrt(x); break; case 2: y = log10(x); break;
        case 3: y = exp(x); break; case 4: y = atan(x); break;
        case 5: y = tan(x); break; case 6: y = acos(x); break;
        case 7: y = asin(x); break; case 8: y = sin(x); break;
        case 9: y = cos(x); break;
        case 10: y = pow(ST(1), x); break;
        case 11: y = atan2(ST(1), x); break;
        default: y = fmod(ST(1), x); break;
        }
        if (op >= 10) c->top = (c->top + 1) & 7;
        ST(0) = y;
    } else if (op <= 22) {
        double x; memcpy(&x, wc3_mem_check(esp + 4, 8), 8);
        FPUSH(op == 20 ? floor(x) : op == 21 ? ceil(x) : sqrt(x));
    } else {
        uint32_t args[4] = {0};
        unsigned argc = op == 34 ? 1 : (op == 35 || op == 38) ? 2 : op == 37 ? 4 : 3;
        memcpy(args, wc3_mem_check(esp + 4, argc * 4), argc * 4);
        uint32_t a = args[0], b = args[1], n = args[2];
        switch (op) {
        case 30: case 31:
            memmove(wc3_mem_check(a,n), wc3_mem_check(b,n), n); result = a; break;
        case 32: memset(wc3_mem_check(a,n), b & 255u, n); result = a; break;
        case 33: {
            const uint8_t *x = wc3_mem_check(a,n), *y = wc3_mem_check(b,n);
            for (uint32_t i=0;i<n;i++) if (x[i]!=y[i]) { result=(uint32_t)((int)x[i]-y[i]);break; }
            break;
        }
        case 34: result = crt_string_length(a); break;
        case 35: case 36: case 38: case 39:
            result = (uint32_t)crt_compare(a,b,(op==35||op==38)?16u*1024u*1024u:n,op>=38); break;
        case 37:
            if (!crt_sort(c,a,b,n,args[3])) return 0;
            atomic_fetch_add_explicit(&native_counts[id], 1, memory_order_relaxed);
            break;
        }
    }
    /* All of these MSVCR80 imports use cdecl; the caller removes arguments. */
    c->eax = result; c->eip = returned; c->esp = esp + 4;
    return 1;
}
/* Bounded worker-local staging for void OpenGL STATE calls. Records use the
 * existing graphics-batch.mjs wire layout; arrays, uploads and swaps still go
 * through JS, which owns their mirroring and pacing. No guest pointer remains
 * live in a record: vector bytes are copied at the original call. */
#define GRAPHICS_FLUSH_IMPORT UINT32_C(0xfffffffe)
#define GRAPHICS_STAGE_WORDS 8192u
static _Atomic uint32_t graphics_imports[NATIVE_THUNKS];
static _Thread_local uint32_t graphics_stage[GRAPHICS_STAGE_WORDS];
static _Thread_local uint32_t graphics_length;
static _Thread_local int graphics_enabled, graphics_flushing;
static _Thread_local CPU *graphics_owner;
EXPORT(wc3_bind_graphics_import) int wc3_bind_graphics_import(uint32_t id, uint32_t descriptor) {
    if (id >= NATIVE_THUNKS) return 0;
    uint32_t argc = descriptor & 255u, pointer = (descriptor >> 8) & 255u, rule = (descriptor >> 16) & 255u;
    if (descriptor && ((descriptor >> 24) != 0xa5u || argc > 16u || pointer > argc ||
            (!pointer && rule) || (pointer && !((rule > 0u && rule <= 64u) || (rule >= 128u && rule <= 133u))) ||
            (rule >= 128u && argc < ((rule == 130u || rule == 131u) ? 1u : 2u)))) return 0;
    atomic_store_explicit(&graphics_imports[id], descriptor, memory_order_release);
    return 1;
}
EXPORT(wc3_graphics_enable) int wc3_graphics_enable(uint32_t enabled) {
    if (graphics_length || graphics_flushing) return 0;
    graphics_enabled = !!enabled; graphics_owner = NULL; return 1;
}
EXPORT(wc3_graphics_pointer) uintptr_t wc3_graphics_pointer(void) { return (uintptr_t)graphics_stage; }
EXPORT(wc3_graphics_bytes) uint32_t wc3_graphics_bytes(void) { return graphics_length * 4u; }
EXPORT(wc3_graphics_discard) void wc3_graphics_discard(void) {
    /* A host exception unwinds WASM past flush's epilogue. Recovery must not
     * replay those records or preserve its reentrancy guard. */
    graphics_length = 0; graphics_owner = NULL; graphics_flushing = 0;
}
EXPORT(wc3_graphics_flush) void wc3_graphics_flush(CPU *c) {
    if (!graphics_length) return;
    if (graphics_flushing) wc3_cpu_fault(c, c->eip, "Reentrant native graphics flush");
    graphics_flushing = 1;
    wc3_host_call(GRAPHICS_FLUSH_IMPORT, graphics_owner ? graphics_owner : c);
    graphics_flushing = 0; graphics_length = 0; graphics_owner = NULL;
}
static int native_graphics_import(uint32_t id, CPU *c) {
    if (!graphics_enabled || id >= NATIVE_THUNKS) return 0;
    uint32_t descriptor = atomic_load_explicit(&graphics_imports[id], memory_order_acquire);
    if (!descriptor) return 0;
    if (graphics_flushing) wc3_cpu_fault(c, c->eip, "Reentrant native graphics record");
    uint32_t argc = descriptor & 255u, pointer = (descriptor >> 8) & 255u, rule = (descriptor >> 16) & 255u;
    uint32_t esp = c->esp, args[17];
    memcpy(args, wc3_mem_check(esp, (argc + 1u) * 4u), (argc + 1u) * 4u);
    uint32_t bytes = 0;
    if (pointer) {
        switch (rule) {
        case 128: bytes = args[2] == 0x1204u ? 12u : args[2] >= 0x1200u && args[2] <= 0x1203u ? 16u : 4u; break;
        case 129: bytes = args[2] == 0x1601u ? 4u : 16u; break;
        case 130: bytes = args[1] == 0x0b66u ? 16u : 4u; break;
        case 131: bytes = args[1] == 0x0b53u ? 16u : 4u; break;
        case 132: bytes = args[2] == 0x1004u ? 16u : 4u; break;
        case 133: bytes = args[2] == 0x2500u ? 4u : 16u; break;
        default: bytes = rule; break;
        }
    }
    const void *vector = pointer ? wc3_mem_check(args[pointer], bytes) : NULL;
    uint32_t words = 4u + argc + (pointer ? 1u + ((bytes + 3u) / 4u) : 0u);
    if ((graphics_owner && graphics_owner != c) || graphics_length + words > GRAPHICS_STAGE_WORDS) wc3_graphics_flush(c);
    uint32_t *out = graphics_stage + graphics_length;
    out[0] = words * 4u; out[1] = id; out[2] = args[0]; out[3] = argc;
    memcpy(out + 4, args + 1, argc * 4u);
    if (pointer) { out[4 + argc] = bytes; memcpy(out + 5 + argc, vector, bytes); }
    graphics_owner = c; graphics_length += words;
    c->eax = 0; c->esp = esp + (argc + 1u) * 4u; c->eip = args[0];
    return 1;
}
void wc3_record_dispatch(CPU *c, uint32_t address) {
    Wc3Context *context = context_for(c);
    context->last_address = address;
    context->trace[context->trace_index++ % 128] = address;
    if (++context->dispatches > context->dispatch_budget) wc3_cpu_fault(c, address, "Guest dispatch budget exhausted");
}
void dispatch_indirect(CPU *c, uint32_t address) {
    wc3_record_dispatch(c, address);
    if (address == return_sentinel) { c->eip = address; return; }
    if (address >= 0xf1000000u && address < 0xf2000000u) {
        uint32_t id = (address - 0xf1000000u) / 16;
        if (native_graphics_import(id,c)) return;
        wc3_graphics_flush(c);
        if (!native_import(id,c)) wc3_host_call(id, c);
        return;
    }
    guest_fn_t function = find_function(address);
    if (function) { function(c); TAIL_RESUME(c); return; }
    wc3_cpu_fault(c, address, "No lifted function for guest target");
}
#ifdef WC3_TAIL_TRAMPOLINE
/* Set by DISPATCH_TAIL just before its function returns, cleared by the
 * caller at once (cpu.h): nothing runs in between, so a host exception never
 * leaves it set. Per WASM instance, that is per guest thread. */
_Thread_local uint32_t wc3_tail_pending;
void wc3_tail_resume(CPU *c) {
    do { wc3_tail_pending = 0; dispatch_tail(c); } while (wc3_tail_pending);
}
#endif
void dispatch_tail(CPU *c) {
    uint32_t address = c->eip;
    wc3_record_dispatch(c, address);
    if (address == return_sentinel) return;
    if (address >= 0xf1000000u && address < 0xf2000000u) {
        uint32_t id = (address - 0xf1000000u) / 16;
        if (native_graphics_import(id,c)) return;
        wc3_graphics_flush(c);
        if (!native_import(id,c)) wc3_host_call(id, c);
        return;
    }
    guest_fn_t function = find_function(address);
    if (!function) wc3_cpu_fault(c, address, "No lifted function for guest tail target");
#if defined(__wasm__) && !defined(WC3_TAIL_TRAMPOLINE)
    __attribute__((musttail)) return function(c);
#else
    function(c);
#endif
}

EXPORT(wc3_init) int wc3_init(uint32_t capacity) {
    if (g_mem) { snprintf(error_text, sizeof(error_text), "Runtime already initialized"); return 0; }
    if (capacity < 0x1000000u || capacity > 0x80000000u) return 0;
#if WC3_FIXED_GUEST
    /* The guest window (cpu.h) starts after the initial native arena. Growing
     * builds cap the native allocator there; legacy/compact builds allocate
     * further native memory only after their fully committed guest window. */
    if (capacity > WC3_GUEST_WINDOW - 16u) { snprintf(error_text, sizeof(error_text), "Guest capacity exceeds the guest window"); return 0; }
    size_t pages = __builtin_wasm_memory_size(0);
    if (pages > WC3_GUEST_BASE / 65536u) {
        snprintf(error_text, sizeof(error_text), "Runtime memory grew past the guest base before wc3_init");
        return 0;
    }
    size_t end = ((size_t)WC3_GUEST_BASE + WC3_GUEST_WINDOW + 16u + 65535u) / 65536u;
#if WC3_GROWING_GUEST
    /* Boot only needs the main stack and TEB; images and the heap commit
     * their ranges later. The native allocator remains in the initial arena. */
    end = ((size_t)WC3_GUEST_BASE + WC3_MAIN_STACK_TOP + 0x1000u + 65535u) / 65536u;
#endif
    if (__builtin_wasm_memory_grow(0, end - pages) == (size_t)-1) {
        snprintf(error_text, sizeof(error_text), "Cannot allocate guest address space");
        return 0;
    }
    g_mem = (uint8_t *)(uintptr_t)WC3_GUEST_BASE;
#else
    /* 16 bytes of slack: the fast access check tests only the start address. */
    g_mem = malloc((size_t)capacity + 16);
    if (!g_mem) { snprintf(error_text, sizeof(error_text), "Cannot allocate guest address space"); return 0; }
#endif
    g_mem_size = capacity;
    if (!wc3_memory_permissions_init(capacity)) return 0;
    wc3_memory_protect(0, 0x10000, 0);
    wc3_pe_loader_init(&loader, g_mem, capacity);
    for (unsigned i = 0; i < wc3_table_count; ++i) entry_count += *wc3_tables[i].count;
    entries = malloc((entry_count ? entry_count : 1) * sizeof(Entry));
    if (!entries) return 0;
    uint32_t out = 0;
    for (unsigned i = 0; i < wc3_table_count; ++i)
        for (uint32_t j = 0; j < *wc3_tables[i].count; ++j)
            entries[out++] = (Entry){wc3_tables[i].addresses[j], wc3_tables[i].functions[j]};
    qsort(entries, entry_count, sizeof(Entry), compare_entry);
    for (uint32_t i = 1; i < entry_count; ++i)
        if (entries[i-1].address == entries[i].address) { snprintf(error_text, sizeof(error_text), "Overlapping lifted module addresses"); return 0; }
    uint32_t main_esp = capacity > WC3_MAIN_STACK_TOP + 0x1000u ? WC3_MAIN_STACK_TOP : capacity - 0x1000u;
    memset(g_mem + 0x00c00000, 0, 0x20000);
    if (!wc3_context_init(&main_context.cpu, 1, main_esp - 0x100000u, 0x101000u, 0x00c00000u)) return 0;
    main_context.cpu.esp = main_esp; /* Preserve the existing main-thread boot stack. */
    MR32(0x00c10008) = 0x00400000;
    MR32(0x00c100a4) = 5; MR32(0x00c100a8) = 1;
    return 1;
}

EXPORT(wc3_memory_base) uintptr_t wc3_memory_base(void) { return (uintptr_t)g_mem; }
EXPORT(wc3_memory_capacity) uint32_t wc3_memory_capacity(void) { return (uint32_t)g_mem_size; }
EXPORT(wc3_cpu_pointer) uintptr_t wc3_cpu_pointer(void) { return (uintptr_t)&main_context.cpu; }
EXPORT(wc3_permissions_pointer) uintptr_t wc3_permissions_pointer(void) { return (uintptr_t)g_page_access; }
EXPORT(wc3_protect_guest) int wc3_protect_guest(uint32_t address, uint32_t size, int access) { return wc3_memory_protect(address, size, access); }
EXPORT(wc3_error_pointer) uintptr_t wc3_error_pointer(void) { return (uintptr_t)error_text; }
EXPORT(wc3_trace_pointer) uintptr_t wc3_trace_pointer(void) { return (uintptr_t)main_context.trace; }
EXPORT(wc3_trace_count) uint32_t wc3_trace_count(void) { return main_context.trace_index; }
EXPORT(wc3_function_count) uint32_t wc3_function_count(void) { return entry_count; }
EXPORT(wc3_cpu_size) uint32_t wc3_cpu_size(void) { return sizeof(CPU); }
EXPORT(wc3_cpu_top_offset) uint32_t wc3_cpu_top_offset(void) { return offsetof(CPU, top); }
EXPORT(wc3_cpu_st_offset) uint32_t wc3_cpu_st_offset(void) { return offsetof(CPU, st); }
EXPORT(wc3_context_set_budget) void wc3_context_set_budget(CPU *c, uint32_t count) {
    /* Zero disables the diagnostic limit for an interactive game session. */
    Wc3Context *context = context_for(c); context->dispatch_budget = count ? count : UINT64_MAX; context->dispatches = 0;
}
EXPORT(wc3_set_budget) void wc3_set_budget(uint32_t count) { wc3_context_set_budget(&main_context.cpu, count); }
EXPORT(wc3_context_trace_pointer) uintptr_t wc3_context_trace_pointer(CPU *c) { return (uintptr_t)context_for(c)->trace; }
EXPORT(wc3_context_trace_count) uint32_t wc3_context_trace_count(CPU *c) { return context_for(c)->trace_index; }
EXPORT(wc3_context_error_pointer) uintptr_t wc3_context_error_pointer(CPU *c) { return (uintptr_t)context_for(c)->error_text; }
EXPORT(wc3_context_depth) uint32_t wc3_context_depth(CPU *c) { return context_for(c)->callback_depth; }
EXPORT(wc3_context_recover) int wc3_context_recover(CPU *c, uint32_t previous_depth) {
    Wc3Context *context = context_for(c);
    if (previous_depth > context->callback_depth) return 0;
    /* The caller first restores this instance's exported __stack_pointer.
     * A JS exception skips C epilogues; retained frames recover guest state
     * even when a broker callback is nested inside a suspended worker call. */
    while (context->callback_depth > previous_depth) {
        Wc3CallFrame *frame = &context->frames[--context->callback_depth];
        *c = frame->cpu;
        active_context = frame->previous_active;
    }
    return 1;
}

EXPORT(wc3_context_init) int wc3_context_init(CPU *c, uint32_t tid, uint32_t stack_base, uint32_t stack_size, uint32_t teb_base) {
    Wc3Context *context = context_for(c);
    uint64_t stack_end = (uint64_t)stack_base + stack_size, teb_end = (uint64_t)teb_base + 0x2000;
    if (!g_mem || !tid || stack_size < 0x1000 || stack_base < 0x10000 || teb_base < 0x10000 ||
        (stack_base & 15) || (teb_base & 0xfff) || stack_end > g_mem_size || teb_end > g_mem_size ||
        (stack_base < teb_end && teb_base < stack_end) || context->callback_depth) return 0;
    wc3_mem_check(stack_base, stack_size); /* Validate every committed stack page. */
    memset(wc3_mem_check(teb_base, 0x2000), 0, 0x2000);
    memset(context, 0, sizeof(*context));
    context->magic = CONTEXT_MAGIC; context->dispatch_budget = 10000000;
    c->esp = ((uint32_t)stack_end - 16u) & ~15u;
    c->fcw = 0x027f; c->fs_base = c->gs_base = teb_base;
    MR32(teb_base) = 0xffffffffu;
    MR32(teb_base + 4) = (uint32_t)stack_end;
    MR32(teb_base + 8) = stack_base;
    MR32(teb_base + 0x18) = teb_base;
    MR32(teb_base + 0x20) = 1;
    MR32(teb_base + 0x24) = tid;
    MR32(teb_base + 0x2c) = teb_base + 0x1000;
    MR32(teb_base + 0x30) = 0x00c10000;
    return 1;
}
EXPORT(wc3_context_create) CPU *wc3_context_create(uint32_t tid, uint32_t stack_base, uint32_t stack_size, uint32_t teb_base) {
    Wc3Context *context = calloc(1, sizeof(*context));
    if (!context) return NULL;
    context->magic = CONTEXT_MAGIC;
    if (!wc3_context_init(&context->cpu, tid, stack_base, stack_size, teb_base)) { free(context); return NULL; }
    return &context->cpu;
}
EXPORT(wc3_context_destroy) int wc3_context_destroy(CPU *c) {
    Wc3Context *context = context_for(c);
    /* Broker calls this only after its worker has stopped. A host exception
     * such as _endthreadex unwinds Wasm without decrementing callback_depth. */
    if (context == &main_context || context == active_context) return 0;
    context->magic = 0; free(context); return 1;
}

EXPORT(wc3_guest_alloc) uint32_t wc3_guest_alloc(uint32_t bytes) {
    uint64_t rounded = ((uint64_t)bytes + 15u) & ~15ull;
    if (!rounded) rounded = 16;
    uint32_t address;
#if WC3_FIXED_GUEST && WC3_GROWING_GUEST
    lock_guest_growth();
    address = atomic_load_explicit(&heap_next, memory_order_relaxed);
    if (address + rounded > WC3_HEAP_LIMIT || address + rounded > g_mem_size ||
        !ensure_guest_unlocked(address + (uint32_t)rounded)) {
        unlock_guest_growth();
        return 0;
    }
    atomic_store_explicit(&heap_next, address + (uint32_t)rounded, memory_order_relaxed);
    unlock_guest_growth();
#else
    address = atomic_load_explicit(&heap_next, memory_order_relaxed);
    do {
        if (address + rounded > WC3_HEAP_LIMIT || address + rounded > g_mem_size) return 0;
    } while (!atomic_compare_exchange_weak_explicit(&heap_next, &address, address + (uint32_t)rounded,
                                                   memory_order_relaxed, memory_order_relaxed));
#endif
    memset(g_mem + address, 0, (size_t)rounded);
    return address;
}
EXPORT(wc3_load) uint32_t wc3_load(const char *name, const uint8_t *bytes, uint32_t size) {
    Wc3Module *module = NULL;
    if (!wc3_pe_load(&loader, name, bytes, size, 0, &module, error_text, sizeof(error_text))) return 0;
    return module->base;
}
EXPORT(wc3_load_at) uint32_t wc3_load_at(const char *name, const uint8_t *bytes, uint32_t size, uint32_t base) {
    Wc3Module *module = NULL;
    if (!wc3_pe_load(&loader, name, bytes, size, base, &module, error_text, sizeof(error_text))) return 0;
    return module->base;
}
EXPORT(wc3_module) uint32_t wc3_module(const char *name) {
    Wc3Module *m = wc3_pe_find(&loader, name);
    return m ? m->base : 0;
}
static uint32_t resolve_export(Wc3Module *module, const char *name, uint32_t ordinal, unsigned depth) {
    Wc3Export result;
    if (depth > 16) return 0;
    if (!wc3_pe_export(module, name, ordinal, &result, error_text, sizeof(error_text))) return 0;
    if (!result.forwarded) return result.address;
    char library[128], symbol[256];
    const char *dot = strrchr(result.forwarder, '.');
    if (!dot || (size_t)(dot - result.forwarder) > 120) return 0;
    snprintf(library, sizeof(library), "%.*s.dll", (int)(dot - result.forwarder), result.forwarder);
    snprintf(symbol, sizeof(symbol), "%s", dot + 1);
    Wc3Module *target = wc3_pe_find(&loader, library);
    const char *forward_name = symbol[0] == '#' ? NULL : symbol;
    uint32_t forward_ord = forward_name ? 0 : (uint32_t)strtoul(symbol + 1, NULL, 10);
    return target ? resolve_export(target, forward_name, forward_ord, depth + 1) : wc3_host_resolve(library, forward_name, forward_ord);
}
EXPORT(wc3_export) uint32_t wc3_export(uint32_t base, const char *name, uint32_t ordinal) {
    Wc3Module *m = wc3_pe_find_address(&loader, base);
    return m ? resolve_export(m, name, ordinal, 0) : 0;
}
static int resolve_import(void *unused, const char *library, const char *name, uint16_t ordinal, uint32_t *address) {
    (void)unused;
    Wc3Module *m = wc3_pe_find(&loader, library);
    *address = m ? resolve_export(m, name, ordinal, 0) : wc3_host_resolve(library, name, ordinal);
    return *address != 0;
}
EXPORT(wc3_link) int wc3_link(void) {
    for (unsigned i = 0; i < loader.module_count; ++i)
        if (!wc3_pe_link(&loader.modules[i], resolve_import, NULL, error_text, sizeof(error_text))) return 0;
    return 1;
}
EXPORT(wc3_call_context) uint32_t wc3_call_context(CPU *c, uint32_t address, uint32_t argc, const uint32_t *args) {
    Wc3Context *context = context_for(c);
    if (argc > 64 || (argc && !args) || context->callback_depth >= 128)
        wc3_cpu_fault(c, address, "Guest callback nesting/arguments limit");
    uint32_t depth = context->callback_depth;
    Wc3CallFrame *frame = &context->frames[depth];
    frame->cpu = *c; frame->previous_active = active_context;
    context->callback_depth = depth + 1;
    active_context = context;
    for (uint32_t i = argc; i > 0; --i) { c->esp -= 4; MR32(c->esp) = args[i - 1]; }
    c->esp -= 4; MR32(c->esp) = return_sentinel;
    c->eip = address;
    dispatch_indirect(c, address);
    uint32_t result = c->eax;
    *c = frame->cpu;
    context->callback_depth = depth;
    active_context = frame->previous_active;
    return result;
}
EXPORT(wc3_call) uint32_t wc3_call(uint32_t address, uint32_t argc, const uint32_t *args) {
    return wc3_call_context(&main_context.cpu, address, argc, args);
}
typedef struct { CPU *cpu; uint32_t reserved; } Wc3Initialization;
static int initialize_module(void *opaque, Wc3Module *module, uint32_t entry, uint32_t base, uint32_t reason) {
    Wc3Initialization *initialization = opaque;
    uint32_t args[] = {base, reason, initialization->reserved};
    int success = wc3_call_context(initialization->cpu, entry, 3, args) != 0;
    if (success && reason == WC3_PE_DLL_PROCESS_ATTACH) {
        uint32_t count = atomic_load_explicit(&initialized_count, memory_order_relaxed);
        if (count >= WC3_PE_MAX_MODULES) wc3_cpu_fault(NULL, base, "DLL initialization order overflow");
        initialization_order[count] = (uint32_t)(module - loader.modules);
        atomic_store_explicit(&initialized_count, count + 1, memory_order_release);
    }
    return success;
}
EXPORT(wc3_initialize_modules) int wc3_initialize_modules(void) {
    Wc3Initialization initialization = {&main_context.cpu, 0x00c1f000u};
    for (unsigned i = 0; i < loader.module_count; ++i)
        if (!wc3_pe_initialize(&loader.modules[i], initialize_module, &initialization, error_text, sizeof(error_text))) return 0;
    return 1;
}
EXPORT(wc3_initialize_startup) int wc3_initialize_startup(uint32_t base) {
    Wc3Module *module = wc3_pe_find_address(&loader, base);
    if (!module || module->base != base || module->is_dll) {
        snprintf(error_text, sizeof(error_text), "Startup image is not a loaded executable"); return 0;
    }
    /* Windows supplies a non-NULL reserved argument to statically loaded
     * dependencies. Only this executable's dependency tree starts here;
     * mapped images requested later by LoadLibrary receive NULL instead. */
    Wc3Initialization initialization = {&main_context.cpu, 0x00c1f000u};
    return wc3_pe_initialize(module, initialize_module, &initialization, error_text, sizeof(error_text));
}
EXPORT(wc3_initialize_library) int wc3_initialize_library(CPU *cpu, uint32_t base) {
    context_for(cpu);
    Wc3Module *module = wc3_pe_find_address(&loader, base);
    if (!module || module->base != base) {
        snprintf(error_text, sizeof(error_text), "Library is not mapped"); return 0;
    }
    Wc3Initialization initialization = {cpu, 0};
    return wc3_pe_initialize(module, initialize_module, &initialization, error_text, sizeof(error_text));
}
EXPORT(wc3_module_initialized) int wc3_module_initialized(uint32_t base) {
    Wc3Module *module = wc3_pe_find_address(&loader, base);
    return module && module->base == base && module->state >= WC3_PE_INITIALIZING;
}
EXPORT(wc3_entrypoint) uint32_t wc3_entrypoint(uint32_t base) {
    Wc3Module *m = wc3_pe_find_address(&loader, base);
    return m ? m->entrypoint : 0;
}
EXPORT(wc3_disable_thread_calls) int wc3_disable_thread_calls(uint32_t base) {
    Wc3Module *module = wc3_pe_find_address(&loader, base);
    /* Windows refuses the optimization when a DLL has static TLS. */
    if (!module || module->base != base || !module->is_dll || module->directory_size[9]) return 0;
    atomic_store_explicit(&thread_calls_disabled[module - loader.modules], 1, memory_order_release);
    return 1;
}
EXPORT(wc3_context_thread_notify) int wc3_context_thread_notify(CPU *c, uint32_t reason) {
    context_for(c);
    if (reason != 2 && reason != 3) return 0;
    if (MR32(c->fs_base + 0x24) == 1) return 1;
    uint32_t count = atomic_load_explicit(&initialized_count, memory_order_acquire);
    for (uint32_t i = 0; i < count; ++i) {
        uint32_t index = initialization_order[reason == 2 ? i : count - 1 - i];
        Wc3Module *module = &loader.modules[index];
        if (module->state != WC3_PE_INITIALIZED || !module->entrypoint ||
            atomic_load_explicit(&thread_calls_disabled[index], memory_order_acquire)) continue;
        uint32_t args[] = {module->base, reason, 0};
        /* DllMain's return value only controls PROCESS_ATTACH, not thread notifications. */
        (void)wc3_call_context(c, module->entrypoint, 3, args);
    }
    return 1;
}
