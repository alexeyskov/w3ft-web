import argparse
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
import struct

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_runtime", ROOT / "tools/build_runtime.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)
fixture_spec = importlib.util.spec_from_file_location("lift_fixture", ROOT / "tests/test_lift_wc3.py")
fixture = importlib.util.module_from_spec(fixture_spec)
fixture_spec.loader.exec_module(fixture)
try:
    SDK = builder.sdk_path(None)
except ValueError:
    SDK = None


class MapSizeTests(unittest.TestCase):
    GAME = "6d21bd9a0f9fbc8446f455c9e89ac994fed68174426fe608fcb9baefd4dec53c"

    def test_only_the_listed_map_size_comparisons_are_raised(self):
        block = ("    /* {0:08x}  cmp eax, 0x800000 */\n"
                 "    {{ uint32_t _a=c->eax,_b=0x800000u,_r=_a-_b; FLAGS_SUB_M(_a,_b,_r,32,0x3fu); }}\n")
        offsets = builder.MAP_SIZE_CHECKS[self.GAME]
        source = "".join(block.format(0x02000000 + offset) for offset in offsets) + block.format(0x02401315)
        patched, count = builder.map_size_source(source, 0x02000000, offsets)
        self.assertEqual(count, 3)
        self.assertEqual(patched.count("_b=0x8000000u,"), 3)
        self.assertIn(block.format(0x02401315), patched, "the saved-data limit is not a map limit")
        self.assertEqual(builder.map_size_source(patched, 0x02000000, offsets), (patched, 0))
        # Another image base: other addresses, nothing raised.
        self.assertEqual(builder.map_size_source(source, 0x6f000000, offsets), (source, 0))

    @unittest.skipUnless((ROOT / "var/lift-compact/game/report.json").is_file(), "Lifted game.dll required")
    def test_each_comparison_is_found_once_in_the_lifted_game(self):
        report = json.loads((ROOT / "var/lift-compact/game/report.json").read_text())
        if report.get("sha256") != self.GAME:
            self.skipTest("Another game.dll")
        base = int(report["image_base"], 16)
        found = sum(builder.map_size_source(path.read_text(), base, builder.MAP_SIZE_CHECKS[self.GAME])[1]
                    for path in sorted((ROOT / "var/lift-compact/game").glob("shard_*.c")))
        self.assertEqual(found, 3)


class PlayerSlotTests(unittest.TestCase):
    GAME = "6d21bd9a0f9fbc8446f455c9e89ac994fed68174426fe608fcb9baefd4dec53c"

    def test_player_above_slot_15_gets_no_player_object(self):
        block = ("    /* {0:08x}  mov esi, eax */\n    c->esi = (uint32_t)(c->eax);\n")
        offset = builder.PLAYER_SLOT_CHECKS[self.GAME]
        source = block.format(0x02000000 + offset) + block.format(0x02000000 + offset + 0x40)
        patched, count = builder.player_slot_source(source, 0x02000000, offset)
        self.assertEqual(count, 1)
        self.assertIn("c->esi = MR32(c->esp+0x8u) > 15u ? 0u : (uint32_t)(c->eax);", patched)
        self.assertIn(block.format(0x02000000 + offset + 0x40), patched, "only the Player native changes")
        self.assertEqual(builder.player_slot_source(patched, 0x02000000, offset), (patched, 0))

    @unittest.skipUnless((ROOT / "var/lift-compact/game/report.json").is_file(), "Lifted game.dll required")
    def test_the_slot_load_is_found_once_in_the_lifted_game(self):
        report = json.loads((ROOT / "var/lift-compact/game/report.json").read_text())
        if report.get("sha256") != self.GAME:
            self.skipTest("Another game.dll")
        base = int(report["image_base"], 16)
        found = sum(builder.player_slot_source(path.read_text(), base, builder.PLAYER_SLOT_CHECKS[self.GAME])[1]
                    for path in sorted((ROOT / "var/lift-compact/game").glob("shard_*.c")))
        self.assertEqual(found, 1)


@unittest.skipUnless(fixture.HAVE_DEPS, "Lifter dependencies required")
class BuildInputTests(unittest.TestCase):
    @unittest.skipUnless(SDK, "Local WASI SDK required")
    def test_shared_flag_handoff_is_fenced_in_both_builds(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); image = root / 'fixture.dll'
            data = fixture.pe32_fixture()
            data[0x200:0x280] = b'\xcc' * 0x80
            # Synthetic release/check/conditional-signal function. EDX is a
            # callback that increments [ECX+8]; no game code/assets are used.
            code = bytes.fromhex('c70101000000 8b4104 85c0 7402 ffd2 c3')
            data[0x200:0x200+len(code)] = code
            data[0x240:0x244] = bytes.fromhex('ff4108 c3')
            struct.pack_into('<I', data, 0x400, 0x401040)
            struct.pack_into('<I', data, 0x98+224+8, 0x80)
            image.write_bytes(data)
            fixture.adapter.generate(image, root / 'lift', max_functions=0, image_base=0x02000000)
            source = (root / 'lift/shard_0000.c').read_text()
            protected, count = builder.fence_shared_publications(source)
            self.assertEqual(count, 1)
            self.assertRegex(protected, r'wc3_memory_fence\(\);\s+MR32\(c->ecx\) = \(0x1u\);\s+wc3_memory_fence\(\);')
            self.assertEqual(builder.fence_shared_publications(protected), (protected, 0))
            # A plain initializer without a signaling branch, a different
            # address or a stack store must not become a release handshake.
            for unrelated in (source.replace('DISPATCH_CALL(c,', 'other_call(c,'),
                              source.replace('MR32(c->ecx+0x4u)', 'MR32(c->ebx+0x4u)'),
                              source.replace('c->ecx', 'c->esp')):
                self.assertEqual(builder.fence_shared_publications(unrelated), (unrelated, 0))
            for variant in ('standard', 'compat'):
                builder.build(argparse.Namespace(sdk=SDK, module_dirs=[root / 'lift'], output=root / 'build',
                    jobs=1, objects_only=False, variant=variant, memory_layout='compact'))
            tested = subprocess.run(['node', str(ROOT / 'tests/shared_publication_fixture.mjs'), str(root)],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
            self.assertIn('compat publication passed', tested.stdout)

    @unittest.skipUnless(SDK, "Local WASI SDK required")
    def test_relocated_module_executes_in_the_compact_window(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); image = root / 'fixture.dll'; image.write_bytes(fixture.pe32_fixture())
            fixture.adapter.generate(image, root / 'lift', max_functions=0, image_base=0x02000000)
            for variant in ('standard', 'compat'):
                builder.build(argparse.Namespace(sdk=SDK, module_dirs=[root / 'lift'], output=root / 'build',
                    jobs=1, objects_only=False, variant=variant, memory_layout='compact'))
            tested = subprocess.run(['node', str(ROOT / 'tests/compact_runtime_test.mjs'), str(root)],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
            self.assertIn('compact relocation passed', tested.stdout)

    def test_compact_layout_rejects_old_modules_and_overlapping_reserved_regions(self):
        module = lambda base, size=0x10000: {'name':'game', 'report':{'image_base':hex(base), 'image_size':size}}
        good = builder.memory_layout('compact', [module(0x02000000)])
        self.assertEqual(good['guest_window'], 512 * 1024 * 1024)
        self.assertGreater(good['heap_limit'] - good['heap_base'], 400 * 1024 * 1024)
        for base in (0x6f000000, 0x00c00000, 0x01ff0000, 0x04000000):
            with self.subTest(base=hex(base)), self.assertRaisesRegex(ValueError, 'does not fit'):
                builder.memory_layout('compact', [module(base)])
        with self.assertRaisesRegex(ValueError, 'does not fit'):
            builder.memory_layout('compact', [module(0x02000000), module(0x02000000)])
        old = module(0x02000000); del old['report']['image_size']
        with self.assertRaisesRegex(ValueError, 'Regenerate'):
            builder.memory_layout('compact', [old])

    def test_partial_module_cannot_be_published_as_complete_build_input(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); image = root / "fixture.exe"
            image.write_bytes(fixture.pe32_fixture())
            fixture.adapter.generate(image, root / "lift", max_functions=1)
            with self.assertRaisesRegex(ValueError, "Incomplete generation"):
                builder.module_inputs([root / "lift"])

    @unittest.skipUnless(SDK, "Local WASI SDK required")
    def test_cache_reuses_unchanged_objects_and_invalidates_changed_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); image = root / "fixture.exe"
            image.write_bytes(fixture.pe32_fixture())
            fixture.adapter.generate(image, root / "lift", max_functions=0)
            args = argparse.Namespace(sdk=SDK, module_dirs=[root / "lift"], output=root / "build",
                                      jobs=1, objects_only=True)
            first = builder.build(args)
            second = builder.build(args)
            self.assertEqual(first["cached_objects"], 0)
            self.assertEqual(second["cached_objects"], second["objects"])
            shard = root / "lift/shard_0000.c"
            shard.write_text(shard.read_text() + "\n/* changed source */\n")
            third = builder.build(args)
            self.assertEqual(third["cached_objects"], third["objects"] - 1)
            self.assertFalse(third["linked"])
            self.assertFalse(third["playable"])

    @unittest.skipUnless(SDK, "Local WASI SDK required")
    def test_inlined_callee_change_rebuilds_its_caller_in_another_shard(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); image = root / 'fixture.exe'; image.write_bytes(fixture.pe32_fixture())
            fixture.adapter.generate(image, root / 'lift', max_functions=0)
            lift = root / 'lift'
            # Original synthetic functions: a flag-taking wrapper and its
            # virtual visitor live in different compilation units.
            with (lift / 'decls.h').open('a') as stream:
                stream.write('\nvoid sub_00502000(CPU *restrict c);\n')
            (lift / 'shard_1000.c').write_text('''#include "cpu.h"
#include "decls.h"
void sub_00501000(CPU *restrict c) {
    goto L_00501000;
L_00501000:;
    PUSH32(0x501005u); sub_00502000(c);
    if (MR8(c->esp+0x4u) & 0x1u) c->eax += 1;
    POP32(c->eip); c->esp += 4u; return;
}
''')
            callee = lift / 'shard_1001.c'
            callee.write_text('''#include "cpu.h"
void sub_00502000(CPU *restrict c) {
    goto L_00502000;
L_00502000:;
    if (c->ecx) {
        { uint32_t _ct = c->edx; PUSH32(0x502005u); DISPATCH_CALL(c, _ct); }
    }
    c->eax += 7;
    POP32(c->eip); return;
}
''')
            args = argparse.Namespace(sdk=SDK, module_dirs=[lift], output=root / 'build', jobs=1, objects_only=True)
            first = builder.build(args)
            second = builder.build(args)
            self.assertEqual(second['cached_objects'], first['objects'])
            callee.write_text(callee.read_text().replace('c->eax += 7;', 'c->eax += 9;'))
            third = builder.build(args)
            self.assertEqual(third['cached_objects'], third['objects'] - 2,
                             'The callee and its unchanged caller both need recompilation')

    @unittest.skipUnless(SDK, "Local WASI SDK required")
    def test_compat_variant_links_without_tail_calls_next_to_the_standard_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); image = root / "fixture.exe"
            image.write_bytes(fixture.pe32_fixture())
            fixture.adapter.generate(image, root / "lift", max_functions=0)
            for variant in ("standard", "compat"):
                args = argparse.Namespace(sdk=SDK, module_dirs=[root / "lift"], output=root / "build",
                                          jobs=1, objects_only=False, variant=variant)
                result = builder.build(args)
                self.assertTrue(result["wasm_built"])
            build = root / "build"
            standard = json.loads((build / "build.json").read_text())
            compat = json.loads((build / "build-compat.json").read_text())
            self.assertEqual((standard["artifact"], compat["artifact"]), ("wc3.wasm", "wc3-compat.wasm"))
            self.assertIn("+tail-call", standard["features"])
            self.assertNotIn("+tail-call", compat["features"])
            self.assertEqual(builder.wasm_features(build / "wc3-compat.wasm"), compat["features"])
            self.assertIn("-DWC3_TAIL_TRAMPOLINE=1", compat["configuration"]["flags"])
            self.assertEqual(sorted((item["source"], item["sha256"]) for item in standard["sources"]),
                             sorted((item["source"], item["sha256"]) for item in compat["sources"]),
                             "Both builds record the shards as generated")
            self.assertTrue((build / "objects-compat").is_dir() and (build / "objects").is_dir())
            # The shards themselves stay as the lifter wrote them.
            self.assertNotIn("TAIL_RESUME", "".join(path.read_text() for path in (root / "lift").glob("*.c")))
