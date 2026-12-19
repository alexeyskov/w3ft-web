#!/usr/bin/env python3
"""Build the Warcraft reactor from pinned, generated PE modules.

Incremental objects are keyed by source, headers, compiler and flags. This
build produces a real WASM artifact, not evidence of playable Warcraft.
Both builds turn eligible virtual self-calls into guest-stack loops so deep
script trees do not exhaust the browser's native call stack.

--variant compat builds the same code for engines without WebAssembly tail
calls (Safari before 18.2, Chrome before 112, Firefox before 121) as
wc3-compat.wasm: a lifted tail jump returns and its caller makes it
(runtime/cpu.h), so every direct call in lifted code is followed by
TAIL_RESUME in the copy of the shard that this build compiles.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODULES = [ROOT / "var/lift-compact" / name for name in ("war3", "game", "storm", "ijl15")]
MEMORY_LAYOUTS = {
    "legacy": {"guest_capacity": 0x78000000, "guest_window": 0x80000000, "heap_base": 0x30000000,
               "heap_limit": 0x50000000, "main_stack_top": 0x07fff000, "maximum_pages": 65536},
    "compact": {"guest_capacity": 0x1fff0000, "guest_window": 0x20000000, "heap_base": 0x04000000,
                "heap_limit": 0x1fff0000, "main_stack_top": 0x01fff000, "maximum_pages": 16384},
    "growing": {"guest_capacity": 0x7fff0000, "guest_window": 0x80000000, "heap_base": 0x04000000,
                "heap_limit": 0x7fff0000, "main_stack_top": 0x01fff000, "maximum_pages": 65536},
}
FLAGS = ["--target=wasm32-wasip1-threads", "-pthread", "-matomics", "-mbulk-memory", "-mtail-call",
         "-O2", "-fno-delete-null-pointer-checks", "-std=c11",
         "-Wno-parentheses-equality"]
VARIANTS = {
    "standard": {"artifact": "wc3.wasm", "metadata": "build.json", "objects": "objects", "link_log": "link.log"},
    "compat": {"artifact": "wc3-compat.wasm", "metadata": "build-compat.json", "objects": "objects-compat",
               "link_log": "link-compat.log"},
}
TRAMPOLINE_VERSION = 1
SELF_CALL_VERSION = 2
LOCAL_REGS_VERSION = 2
SHARED_PUBLICATION_VERSION = 1
# A call statement of its own: at the start of a line or after ; { }.
DIRECT_CALL = re.compile(r"(?:^|(?<=[;{}]))[ \t]*sub_[0-9a-f]{8}\(c\);", re.M)
CALL_LIKE = re.compile(r"\bsub_[0-9a-f]{8}\(")
DEFINITION = re.compile(r"^void sub_[0-9a-f]{8}\(CPU \*restrict c\) \{(?: LR_ENTER;)?$", re.M)
FUNCTION_BODY = re.compile(r"(^void sub_([0-9a-f]{8})\(CPU \*restrict c\) \{\n)(.*?)(^\})", re.M | re.S)
INDIRECT_CALL = re.compile(r"\{ uint32_t _ct = ([^;\n]+); PUSH32\((0x[0-9a-f]+u)\); DISPATCH_CALL\(c, _ct\); \}")
GUEST_RETURN = re.compile(r"(POP32\(c->eip\);(?: c->esp \+= [0-9]+u;)? )return;")
DIRECT_GUEST_CALL = re.compile(r"PUSH32\((0x[0-9a-f]+u)\); sub_([0-9a-f]{8})\(c\);")
_local_spec = importlib.util.spec_from_file_location("wc3_local_regs", ROOT / "tools/local_regs.py")
_local_regs = importlib.util.module_from_spec(_local_spec)
_local_spec.loader.exec_module(_local_regs)
_wide_spec = importlib.util.spec_from_file_location("wc3_widescreen", ROOT / "tools/widescreen.py")
_widescreen = importlib.util.module_from_spec(_wide_spec)
_wide_spec.loader.exec_module(_widescreen)


# Warcraft III 1.26 refuses LAN maps over 8 MiB ("Слишком большой размер
# файла", NETERROR_MAPFILEBADSIZE): game.dll compares a map's size with
# 0x800000 in three places. Patch 1.29 raised the limit to 128 MiB, which is
# also the largest file the runtime lets the game write (a LAN download). The
# comparisons are raised in the lifted C; the image itself stays unchanged.
# Offsets are from game.dll's image base, for the one game.dll listed by its
# SHA-256; each comparison must be found exactly once. game.dll+0x401315
# also compares with 0x800000, but it limits other data the game writes to a
# file, not maps, and stays.
MAP_SIZE_LIMIT = 0x8000000
MAP_SIZE_CHECKS = {
    "6d21bd9a0f9fbc8446f455c9e89ac994fed68174426fe608fcb9baefd4dec53c": (
        0x6577e3,  # loading the map chosen for a LAN game: 0x33 (NETERROR_MAPFILEBADSIZE) above the limit
        0x66ed7e,  # a game's map record from the network (path, size, checksums): dropped above the limit
        0x67ec60,  # the same record in the second network handler
    ),
}
MAP_SIZE_VERSION = 1


def map_size_source(text, image_base, offsets):
    """Raise Warcraft's 8 MiB map-size comparisons at these offsets."""
    count = 0
    for offset in offsets:
        pattern = re.compile(rf"(/\* {image_base + offset:08x}  cmp eax, 0x800000 \*/\n[ \t]*"
                             r"\{ uint32_t _a=c->eax,_b=)0x800000u,")
        text, found = pattern.subn(rf"\g<1>0x{MAP_SIZE_LIMIT:x}u,", text)
        count += found
    return text, count


# JASS Player(i) in 1.26 reads the game's players[i] without a bounds check
# (game.dll+0x3a1650). Maps made for 1.29+, which has 24 player slots, call
# Player(20): 1.26 takes the neighbouring field (12) for a player object and
# faults on the null page, on Windows as here (SurvivalChaos 3.9p
# "compatible"). Above slot 15 the native now gets no player object and
# returns null, as for a player that does not exist; slots 0-15 are unchanged.
PLAYER_SLOT_CHECKS = {
    "6d21bd9a0f9fbc8446f455c9e89ac994fed68174426fe608fcb9baefd4dec53c": 0x3bbb47,  # Player: mov esi, eax
}
PLAYER_SLOT_VERSION = 1


def player_slot_source(text, image_base, offset):
    """Return null from JASS Player(i) for i above 15 (unsigned)."""
    # [esp]: the saved esi, [esp+4]: the native's return address, [esp+8]: i.
    pattern = re.compile(rf"(/\* {image_base + offset:08x}  mov esi, eax \*/\n[ \t]*)c->esi = \(uint32_t\)\(c->eax\);")
    return pattern.subn(r"\g<1>c->esi = MR32(c->esp+0x8u) > 15u ? 0u : (uint32_t)(c->eax);", text)


def fence_shared_publications(text):
    """Order a flag-publication / waiter-check handoff on shared WASM memory.

    A small lock-release routine writes 1 through a register, then loads the
    adjacent waiter state and conditionally signals it. Plain WASM loads and
    stores do not provide this inter-thread ordering. On ARM, two contenders
    can both sleep with the lock already free: the releaser saw no waiter and
    the waiter still saw the old lock value. The game's 60-second retry only
    hides the lost wakeup after a long freeze.

    Fence protected writes before publication, and publication before the
    waiter check. Match the instruction shape, not a game address or symbol;
    leave general guest memory accesses and the guest's wait logic unchanged.
    Fences preserve registers/flags and also work for unaligned operands.
    """
    # Generated instructions have a single-line comment. Do not let a failed
    # match backtrack through every subsequent comment in a large function.
    gap = r'\s*(?:/\*[^\n]*\*/\s*)?'
    publication = re.compile(
        r'(?P<store>MR32\((?P<base>c->(?:eax|ecx|edx|ebx|ebp|esi|edi))\) = \(0x1u\);)'
        + rf'(?P<gap>{gap})'
        + r'(?P<check>c->(?:eax|ecx|edx|ebx|ebp|esi|edi) = \(uint32_t\)\(MR32\((?P=base)\+0x4u\)\);)',
        re.S)
    count = 0

    def rewrite(match):
        source = match.group(0)
        # Only the conditional signaling shape, not an ordinary initializer.
        if 'if(CC_E)' not in source or 'DISPATCH_CALL(c,' not in source:
            return source

        def fence(store):
            nonlocal count
            count += 1
            return ('wc3_memory_fence();\n    ' + store['store'] +
                    '\n    wc3_memory_fence();' + store['gap'] + store['check'])

        return publication.sub(fence, source)

    return FUNCTION_BODY.sub(rewrite, text), count


def local_register_source(text):
    """Cache registers within eligible functions after self-recursion lowering.

    A self-call loop deliberately shares CPU state across virtual frames;
    keeping locals there would change that ABI. Its labels (and inlined
    wrappers) are also outside the register pass's CFG. Leave them intact.
    Unknown CPU helpers likewise stay conservative. RG_ is scoped to each
    transformed function so optimized and protected functions can coexist.
    """
    if 'WC3_LREGS' in text or 'LR_ENTER' in text:
        return text, 0
    count = 0

    def rewrite(match):
        nonlocal count
        source = match.group(0)
        if 'wc3_self_' in source or 'wc3_inline_' in source:
            return source
        helpers = set(re.findall(r'\b([A-Za-z_][A-Za-z_0-9]*)\(c\s*[,)]', source))
        known = {'DISPATCH_CALL', 'DISPATCH_TAIL', 'dispatch_indirect', 'cpuid_shim',
                 'eflags_get', 'eflags_set', 'fcompare', 'fsw_get', 'unsupported_insn'}
        if any(name not in known and not re.fullmatch(r'sub_[0-9a-f]{8}', name) for name in helpers):
            return source
        # Indexed aliases to the CPU register union cannot be rewritten by
        # field name. Generated shards currently use the named fields only.
        if re.search(r'\bc->r\[', source):
            return source
        converted = _local_regs.transform(source)
        if 'LR_ENTER' not in converted:
            return source
        count += 1
        return ('#undef RG_\n#define RG_(x) _r_##x\n' + converted +
                '\n#undef RG_\n#define RG_(x) c->x\n')

    return FUNCTION_BODY.sub(rewrite, text), count


def virtual_callees(sources):
    """Small virtual visitors that can be inlined into deleting wrappers."""
    result = {}
    for source in sources:
        text = source.read_text()
        if 'WC3_LREGS' in text or 'LR_ENTER' in text:
            continue
        for match in FUNCTION_BODY.finditer(text):
            _, address, body, _ = match.groups()
            calls = body.count('DISPATCH_CALL(')
            if (len(body) <= 12000 and 0 < calls <= 2 and calls == len(INDIRECT_CALL.findall(body))
                    and 'DISPATCH_TAIL' not in body and GUEST_RETURN.search(body)
                    and not re.search(r'\breturn\b', GUEST_RETURN.sub('', re.sub(r'/\*.*?\*/', '', body, flags=re.S)))):
                result[address] = body
    return result


def inline_virtual_wrappers(text, callees):
    """Expose self-recursion through small C++ scalar-deleting wrappers.

    Such a wrapper calls the destructor body and tests a low-bit stack flag
    before freeing the object. Inlining just one level of its small virtual
    visitor exposes the recursive edge to self_call_source. This is ordinary
    guest-code inlining: PUSH/POP, SEH setup, frees and all other instructions
    still execute. Bounds keep this from duplicating large game functions.
    """
    if 'WC3_LREGS' in text or 'LR_ENTER' in text:
        return text, 0
    count = 0

    def rewrite(match):
        nonlocal count
        header, address, body, end = match.groups()
        if (len(body) > 6000 or 'DISPATCH_CALL' in body or 'DISPATCH_TAIL' in body or
                not re.search(r'MR8\(c->esp\+0x[0-9a-f]+u\) & 0x1u', body)):
            return match.group(0)
        calls = list(DIRECT_GUEST_CALL.finditer(body))
        targets = {call[2] for call in calls if call[2] in callees and call[2] != address}
        if len(targets) != 1:
            return match.group(0)
        target = targets.pop()
        # A single call site gives each inlined return address an unambiguous
        # outer continuation, even after recursive frames have been flattened.
        if sum(call[2] == target for call in calls) != 1:
            return match.group(0)
        serial = 0

        def inline(call):
            nonlocal serial, count
            returned, called = call.groups()
            if called != target:
                return call.group(0)
            prefix = f'wc3_inline_{serial}_'
            serial += 1
            inner = re.sub(r'\bL_([0-9a-f]{8})\b', lambda label: prefix + label[1], callees[called])
            inner = GUEST_RETURN.sub(lambda ret: ret[1] + f'goto {prefix}done;', inner)
            count += 1
            return f'PUSH32({returned}); {{\n{inner}{prefix}done:;\n    }}'

        return header + DIRECT_GUEST_CALL.sub(inline, body) + end

    return FUNCTION_BODY.sub(rewrite, text), count


def self_call_source(text):
    """Keep virtual self-recursion on the guest stack, not the browser stack.

    Unoptimized lifted functions store all long-lived state in CPU/guest
    memory. A virtual call back to the same entry can therefore jump to the
    entry label and RET can jump to its continuation, after performing the
    original PUSH/POP/ret-immediate operations. The per-activation depth is
    essential: an outer caller can have the same guest return address.

    Limit this pass to virtual-call-only functions and inlined deleting
    wrappers with normal returns and no tail exits. Other callees use the usual dispatcher (including
    its compat tail trampoline). No game addresses or map names are used.
    Register-local lifts and unknown call/return shapes stay untouched.
    """
    if 'WC3_LREGS' in text or 'LR_ENTER' in text:
        return text, 0
    optimized = 0

    def rewrite(match):
        nonlocal optimized
        header, address, body, end = match.groups()
        entry = f'L_{address}'
        calls = list(INDIRECT_CALL.finditer(body))
        if (not calls or not GUEST_RETURN.search(body) or f'{entry}:;' not in body or
                len(calls) != body.count('DISPATCH_CALL(') or
                'DISPATCH_TAIL' in body or (CALL_LIKE.search(body) and 'wc3_inline_' not in body) or
                re.search(r'\breturn\b', GUEST_RETURN.sub('', re.sub(r'/\*.*?\*/', '', body, flags=re.S)))):
            return match.group(0)
        continuations = {}

        def call(site):
            target, returned = site.groups()
            number = len(continuations)
            # The lifter may emit the same instruction in overlapping blocks.
            # All copies resume after that instruction; only one label is needed.
            label = continuations.get(returned)
            continuation = ''
            if label is None:
                label = continuations[returned] = f'wc3_self_resume_{number}'
                continuation = f' {label}:;'
            return (f'{{ uint32_t _ct = {target}; PUSH32({returned}); '
                    f'if (_ct == 0x{address}u) {{ ++wc3_self_depth; '
                    f'wc3_record_dispatch(c, _ct); goto {entry}; }} '
                    f'DISPATCH_CALL(c, _ct); }}{continuation}')

        body = INDIRECT_CALL.sub(call, body)
        body = GUEST_RETURN.sub(r'\1goto wc3_self_return;', body)
        returns = ''.join(f'        case {returned}: goto {label};\n' for returned, label in continuations.items())
        body += ('wc3_self_return:;\n'
                 '    if (!wc3_self_depth) return;\n'
                 '    --wc3_self_depth;\n'
                 '    switch (c->eip) {\n' + returns +
                 '        default: wc3_cpu_fault(c, c->eip, "Invalid self-call return address");\n'
                 '    }\n')
        optimized += 1
        return header + '    uint32_t wc3_self_depth = 0;\n' + body + end

    return FUNCTION_BODY.sub(rewrite, text), optimized


def variant_flags(variant):
    if variant == "standard":
        return list(FLAGS)
    return ["-mno-tail-call" if flag == "-mtail-call" else flag for flag in FLAGS] + ["-DWC3_TAIL_TRAMPOLINE=1"]


def trampoline_source(text, name="source"):
    """The compat build's copy of lifted C: TAIL_RESUME after each direct call.

    The lifter writes a direct call only as `sub_XXXXXXXX(c);`. Any other
    reference to a lifted function followed by a parenthesis is refused: a
    call left without TAIL_RESUME would run a pending tail jump at the wrong
    level of the guest stack.
    """
    result, calls = DIRECT_CALL.subn(lambda match: match.group(0) + " TAIL_RESUME(c);", text)
    if len(CALL_LIKE.findall(text)) != calls + len(DEFINITION.findall(text)):
        raise ValueError(f"Unrecognized call to a lifted function in {name}; cannot build without tail calls")
    return result, calls


def wasm_features(path):
    """Feature names from a linked module's target_features section."""
    def leb(stream):
        value = shift = 0
        while True:
            byte = stream.read(1)
            if not byte:
                raise ValueError(f"Truncated WebAssembly module: {path}")
            value |= (byte[0] & 0x7f) << shift; shift += 7
            if byte[0] < 0x80:
                return value
    with path.open("rb") as stream:
        if stream.read(8) != b"\0asm\x01\0\0\0":
            raise ValueError(f"Not a WebAssembly module: {path}")
        while header := stream.read(1):
            size = leb(stream); end = stream.tell() + size
            if header[0] == 0:
                name = stream.read(leb(stream)).decode()
                if name == "target_features":
                    features = []
                    for _ in range(leb(stream)):
                        prefix = stream.read(1).decode()
                        features.append(prefix + stream.read(leb(stream)).decode())
                    return features
            stream.seek(end)
    return []


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sdk_path(explicit):
    if explicit:
        sdk = explicit.resolve()
    else:
        options = sorted((ROOT / "var/toolchains").glob("wasi-sdk-*"))
        sdk = next((path for path in reversed(options) if (path / "bin/clang").is_file()), None)
    if not sdk or not (sdk / "bin/clang").is_file():
        raise ValueError("Unpack wasi-sdk in var/toolchains or provide --sdk PATH")
    return sdk


def module_inputs(folders):
    modules, names, addresses = [], set(), set()
    for folder in folders:
        folder = folder.resolve()
        report_path = folder / "report.json"
        report = json.loads(report_path.read_text())
        name = report.get("module")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z_][a-z0-9_]*", name) or name in names:
            raise ValueError(f"Invalid or duplicate module name in {report_path}")
        if report.get("pending_candidates") or report.get("failed_functions"):
            raise ValueError(f"Incomplete generation in {report_path}; regenerate before linking")
        names.add(name)
        for function in report["functions"]:
            if function["status"] != "generated":
                continue
            address = int(function["address"], 16)
            if address in addresses:
                raise ValueError(f"Overlapping guest function 0x{address:08x}; relocate modules before lifting")
            addresses.add(address)
        sources = sorted(folder.glob("shard_*.c")) + [folder / "fntab.c"]
        if len(sources) < 2 or not all(path.is_file() for path in sources):
            raise ValueError(f"Missing generated C in {folder}")
        modules.append({"name": name, "folder": folder, "report": report, "sources": sources})
    if not modules:
        raise ValueError("At least one generated module is required")
    return modules


def registry_source(modules):
    lines = ['#include "runtime.h"']
    for module in modules:
        prefix = f"wc3_{module['name']}"
        lines += [f"extern const uint32_t {prefix}_count;",
                  f"extern const uint32_t {prefix}_address[];",
                  f"extern const guest_fn_t {prefix}_function[];"]
    lines.append("const Wc3LiftTable wc3_tables[] = {")
    for module in modules:
        prefix = f"wc3_{module['name']}"
        lines.append(f"    {{ &{prefix}_count, {prefix}_address, {prefix}_function }},")
    lines += ["};", f"const unsigned wc3_table_count = {len(modules)}u;", ""]
    return "\n".join(lines)


def memory_layout(name, modules):
    layout = dict(MEMORY_LAYOUTS[name])
    if name in ("compact", "growing"):
        reserved = [(0, 0x10000), (0x00c00000, 0x00c20000),
                    (layout['main_stack_top'] - 0x100000, layout['main_stack_top'] + 0x1000),
                    (layout['heap_base'], layout['guest_capacity'])]
        for module in modules:
            report = module['report']; start = int(report['image_base'], 16)
            size = report.get('image_size')
            if not isinstance(size, int) or size <= 0:
                raise ValueError('Regenerate modules with make lift-runtime: image_size is required for the compact layout')
            end = start + size
            if start < 0x10000 or end > layout['guest_capacity'] or any(start < high and low < end for low, high in reserved):
                raise ValueError(f"{module['name']} does not fit the {name} layout; regenerate with make lift-runtime")
            reserved.append((start, end))
    return layout


def build(args):
    started = time.monotonic()
    variant = getattr(args, "variant", "standard")
    names = VARIANTS[variant]
    sdk = sdk_path(args.sdk)
    compiler = sdk / "bin/clang"
    version = subprocess.run([str(compiler), "--version"], check=True, capture_output=True, text=True).stdout
    modules = module_inputs(args.module_dirs)
    wide_modules = {module['name']: int(module['report']['image_base'], 16) for module in modules
                    if module['report'].get('sha256') == _widescreen.GAME_HASH}
    callees = virtual_callees(source for module in modules for source in module['sources'])
    map_size = {module['name']: (int(module['report']['image_base'], 16), MAP_SIZE_CHECKS[module['report']['sha256']])
                for module in modules if module['report'].get('sha256') in MAP_SIZE_CHECKS}
    player_slot = {module['name']: (int(module['report']['image_base'], 16), PLAYER_SLOT_CHECKS[module['report']['sha256']])
                   for module in modules if module['report'].get('sha256') in PLAYER_SLOT_CHECKS}
    layout_name = getattr(args, "memory_layout", "legacy")
    layout = memory_layout(layout_name, modules)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    cache = output / names["objects"]
    cache.mkdir(exist_ok=True)
    headers = sorted((ROOT / "runtime").glob("*.h"))
    original_header_hashes = {str(path): digest(path) for path in headers}
    header_key = json.dumps(original_header_hashes, sort_keys=True)
    flags = variant_flags(variant) + (["-DWC3_STRICT_MEMORY=1"] if getattr(args, "strict_memory", False) else [])
    if layout_name == 'growing':
        flags += ['-DWC3_GROWING_GUEST=1']
    flags += [f"-D{name}=0x{layout[key]:x}u" for name, key in (
        ('WC3_GUEST_WINDOW', 'guest_window'), ('WC3_HEAP_BASE', 'heap_base'),
        ('WC3_HEAP_LIMIT', 'heap_limit'), ('WC3_MAIN_STACK_TOP', 'main_stack_top'))]
    configuration = {"compiler": str(compiler), "version": version, "flags": flags,
                     "self_calls": SELF_CALL_VERSION,
                     "local_registers": not getattr(args, 'no_local_registers', False),
                     "local_register_version": LOCAL_REGS_VERSION,
                     "local_register_source": digest(ROOT / 'tools/local_regs.py')}
    if variant != "standard":
        configuration.update(variant=variant, trampoline=TRAMPOLINE_VERSION)
    configuration_key = json.dumps(configuration, sort_keys=True)

    def compile_source(source, module, include=None):
        object_path = cache / module / (source.stem + ".o")
        object_path.parent.mkdir(exist_ok=True)
        hash_path = object_path.with_suffix(".sha256")
        source_hash = digest(source)
        include_hash = digest(include / "decls.h") if include else ""
        text = None
        transforms = {'local_register_functions': 0, 'self_call_loops': 0, 'inlined_wrappers': 0,
                      'shared_publications': 0, 'map_size_checks': 0, 'player_slot_checks': 0, 'widescreen_sites': 0}
        if include:
            text = source.read_text()
            if module in map_size:
                text, transforms['map_size_checks'] = map_size_source(text, *map_size[module])
            if module in player_slot:
                text, transforms['player_slot_checks'] = player_slot_source(text, *player_slot[module])
            text, transforms['shared_publications'] = fence_shared_publications(text)
            text, transforms['inlined_wrappers'] = inline_virtual_wrappers(text, callees)
            text, transforms['self_call_loops'] = self_call_source(text)
            if configuration['local_registers']:
                text, transforms['local_register_functions'] = local_register_source(text)
            if module in wide_modules:
                text, transforms['widescreen_sites'] = _widescreen.transform(text, wide_modules[module])
            if variant == "compat":
                text, _ = trampoline_source(text, str(source))
        # An inlined visitor can live in another shard. Hash the actual input
        # as well as the original source so changing it invalidates its callers.
        compiled_hash = hashlib.sha256(text.encode()).hexdigest() if text is not None else source_hash
        key = hashlib.sha256((source_hash + compiled_hash + include_hash + header_key + configuration_key).encode()).hexdigest()
        if object_path.exists() and hash_path.exists() and hash_path.read_text().strip() == key:
            return {"path": object_path, "cached": True, "source": str(source), "sha256": source_hash, "module": module, **transforms}
        temporary = object_path.with_suffix(".tmp.o")
        command = [str(compiler), *flags, "-I" + str(ROOT / "runtime")]
        if include:
            command += ["-I" + str(include)]
        if include:
            # Lifted C goes to the compiler from memory; the shards stay as generated.
            command += ["-x", "c", "-c", "-", "-o", str(temporary)]
        else:
            command += ["-c", str(source), "-o", str(temporary)]
        process = subprocess.run(command, input=text, capture_output=True, text=True)
        object_path.with_suffix(".log").write_text(process.stdout + process.stderr)
        if process.returncode:
            temporary.unlink(missing_ok=True)
            raise RuntimeError(f"Compile failed: {source}\n{process.stderr[-6000:]}")
        temporary.replace(object_path)
        hash_path.write_text(key + "\n")
        return {"path": object_path, "cached": False, "source": str(source), "sha256": source_hash, "module": module, **transforms}

    jobs = [(source, module["name"], module["folder"])
            for module in modules for source in module["sources"]]
    objects = []
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        futures = [executor.submit(compile_source, *job) for job in jobs]
        for index, future in enumerate(as_completed(futures), 1):
            objects.append(future.result())
            if index % 100 == 0 or index == len(jobs):
                print(json.dumps({"phase": "objects", "done": index, "total": len(jobs),
                                  "cached": sum(item["cached"] for item in objects),
                                  "seconds": round(time.monotonic() - started)}), flush=True)
    for name, (_, offsets) in map_size.items():
        found = sum(item['map_size_checks'] for item in objects if item['module'] == name)
        if found != len(offsets):
            raise RuntimeError(f"Found {found} of {len(offsets)} map-size comparisons in {name}; "
                               "the lifted code does not match the known game.dll")
    for name in player_slot:
        found = sum(item['player_slot_checks'] for item in objects if item['module'] == name)
        if found != 1:
            raise RuntimeError(f"Found {found} JASS Player(i) slot loads in {name}; the lifted code does not match the known game.dll")
    for name in wide_modules:
        found = sum(item['widescreen_sites'] for item in objects if item['module'] == name)
        if found != _widescreen.EXPECTED:
            raise RuntimeError(f'Found {found} of {_widescreen.EXPECTED} widescreen sites; rebuild the known game.dll')
    if args.objects_only:
        return {"objects": len(objects), "cached_objects": sum(item["cached"] for item in objects),
                "linked": False, "playable": False}
    # The runtime is intentionally compiled last: its implementation can be
    # completed while independent game shards compile. Headers must stay fixed.
    if {str(path): digest(path) for path in headers} != original_header_hashes:
        raise RuntimeError("Runtime headers changed during compilation; rerun to rebuild affected objects")
    registry = output / "registry.c"
    registry.write_text(registry_source(modules))
    for source in [ROOT / "runtime/cpu.c", ROOT / "runtime/pe.c", ROOT / "runtime/runtime.c", ROOT / "runtime/widescreen.c", registry]:
        objects.append(compile_source(source, "runtime"))
    if {str(path): digest(path) for path in headers} != original_header_hashes:
        raise RuntimeError("Runtime headers changed during final compilation; rerun")
    wasm = output / names["artifact"]
    temporary = wasm.with_suffix(".tmp.wasm")
    link_flags = [f"-Wl,--import-memory,--export-memory,--shared-memory,--max-memory={layout['maximum_pages'] * 65536}",
                  "-Wl,--initial-memory=67108864", "-Wl,-z,stack-size=16777216",
                  "-Wl,--export=malloc,--export=free,--export=_initialize,--no-entry",
                  "-Wl,--export=__stack_pointer,--export=__wasm_init_tls,--export=__tls_size,--export=__tls_align",
                  "-nostartfiles"]
    # wasi-sdk 34's threads target rejects -mexec-model=reactor. Select its
    # shipped reactor startup object explicitly instead of a command _start.
    reactor = sdk / "share/wasi-sysroot/lib/wasm32-wasip1-threads/crt1-reactor.o"
    if not reactor.is_file():
        raise RuntimeError(f"Missing WASI reactor startup: {reactor}")
    command = [str(compiler), *flags, *link_flags,
               str(reactor),
               *(str(item["path"]) for item in sorted(objects, key=lambda item: str(item["path"]))),
               "-lm", "-o", str(temporary)]
    process = subprocess.run(command, capture_output=True, text=True)
    (output / names["link_log"]).write_text(process.stdout + process.stderr)
    if process.returncode:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(f"WASM link failed; see {output / names['link_log']}\n{process.stderr[-8000:]}")
    features = wasm_features(temporary)
    if variant == "compat" and "+tail-call" in features:
        temporary.unlink(missing_ok=True)
        raise RuntimeError("The compat module still uses WebAssembly tail calls")
    temporary.replace(wasm)
    result = {
        "schema": 1, "artifact": names["artifact"], "variant": variant, "features": features,
        "shared_publication_version": SHARED_PUBLICATION_VERSION,
        "widescreen_version": _widescreen.VERSION if wide_modules else 0,
        # The largest map a LAN game hosts or joins (see MAP_SIZE_CHECKS).
        "map_size_limit": MAP_SIZE_LIMIT if map_size else 0x800000, "map_size_version": MAP_SIZE_VERSION,
        # JASS Player(i) above slot 15 returns null (see PLAYER_SLOT_CHECKS).
        "player_slot_version": PLAYER_SLOT_VERSION if player_slot else 0,
        "sha256": digest(wasm), "bytes": wasm.stat().st_size,
        "configuration": configuration, "link_flags": link_flags, "runtime_headers": original_header_hashes,
        "memory": {"import": "env.memory", "shared": True, "initial_pages": 1024,
                   "stack_bytes": 16777216, "guest_base": 0x04000000, **layout,
                   "layout": layout_name},
        "worker_abi": {"version": 1, "shared_instances": True,
                       "initialization": ["instantiate with existing env.memory", "set __stack_pointer", "__wasm_init_tls(nativeTlsBase)"],
                       "initialize_main_instance_only": True, "context": "wc3_context_create/call_context/destroy",
                       "tls_size": "__tls_size.value", "tls_alignment": "__tls_align.value", "stack_alignment": 16,
                       "guest_teb_bytes": 8192},
        "modules": [{"name": module["name"], "image": module["report"]["image"],
                     "image_sha256": module["report"]["sha256"],
                     "sha256": module["report"]["sha256"],
                     "liftDirectory": str(module["folder"].relative_to(ROOT)) if module["folder"].is_relative_to(ROOT) else str(module["folder"]),
                     "symbol": f"wc3_{module['name']}",
                     "image_base": module["report"]["image_base"],
                     **({"jump_table_sites": module["report"]["jump_table_sites"]}
                        if "jump_table_sites" in module["report"] else {}),
                     "functions": module["report"]["generated_functions"],
                     "unsupported_instructions": module["report"]["unsupported_instructions"]}
                    for module in modules],
        "sources": [{key: value for key, value in item.items() if key not in ("path", "cached", "module")} for item in objects],
        "optimizations": {key: sum(item[key] for item in objects) for key in (
            'local_register_functions', 'self_call_loops', 'inlined_wrappers', 'shared_publications', 'map_size_checks', 'player_slot_checks', 'widescreen_sites')},
        "strict_memory": bool(getattr(args, "strict_memory", False)),
        "wasm_built": True, "playable": False, "campaign_verified": False, "multiplayer_verified": False,
        "elapsed_seconds": round(time.monotonic() - started, 2),
    }
    (output / names["metadata"]).write_text(json.dumps(result, indent=2) + "\n")
    return {key: result[key] for key in ("artifact", "sha256", "bytes", "wasm_built", "playable", "elapsed_seconds")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", type=Path)
    parser.add_argument("--module-dirs", type=Path, nargs="+", default=DEFAULT_MODULES)
    parser.add_argument("--output", type=Path, default=ROOT / "var/runtime")
    parser.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 8))
    parser.add_argument("--objects-only", action="store_true")
    parser.add_argument("--variant", choices=sorted(VARIANTS), default="standard",
                        help="compat: wc3-compat.wasm for engines without WebAssembly tail calls")
    parser.add_argument("--memory-layout", choices=sorted(MEMORY_LAYOUTS), default="growing",
                        help="growing: demand-grown 2 GiB window; compact: fixed 512 MiB; legacy: original DLL bases")
    parser.add_argument('--no-local-registers', action='store_true',
                        help='Disable register caching for compiler A/B comparisons')
    parser.add_argument("--strict-memory", action="store_true",
                        help="Diagnostic build: guest accesses also check page permissions (slower)")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    try:
        print(json.dumps(build(args), indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"build_runtime: {exc}\n")


if __name__ == "__main__":
    main()
