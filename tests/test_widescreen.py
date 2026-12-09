import importlib.util
from pathlib import Path
import shutil,subprocess,tempfile,unittest
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('wide',ROOT/'tools/widescreen.py')
wide=importlib.util.module_from_spec(spec);spec.loader.exec_module(wide)
class WidescreenTests(unittest.TestCase):
    def test_layout_and_projection(self):
        compiler=shutil.which('clang') or shutil.which('cc')
        if not compiler:self.skipTest('C compiler required')
        with tempfile.TemporaryDirectory() as temp:
            binary=Path(temp)/'wide'
            built=subprocess.run([compiler,'-std=c11','-O2','-I'+str(ROOT/'runtime'),str(ROOT/'runtime/widescreen.c'),str(ROOT/'tests/widescreen_fixture.c'),'-lm','-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(built.returncode,0,built.stderr)
            tested=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(tested.returncode,0,tested.stderr)
    def test_static_operands_and_wrappers(self):
        source='/* 024c6488  fld qword ptr [0x28768b0] */\n    FPUSH(MRF64(0x28768b0u));\nvoid sub_02606770(CPU *restrict c) { LR_ENTER;\n    original();\n }\n'
        result,count=wide.transform(source,0x2000000)
        self.assertEqual(count,2)
        self.assertIn('FPUSH(wc3_wide_width())',result)
        self.assertIn('static void wide_original_02606770',result)
        self.assertIn('wc3_wide_point(c)',result)
        self.assertIn('wide_original_02606770(c); TAIL_RESUME(c)',result)
        self.assertEqual(wide.transform(source,0x10000000),(source,0))
        with self.assertRaisesRegex(ValueError,'operand mismatch'):
            wide.transform(source.replace('0x28768b0u','0x28768b8u'),0x2000000)
    def test_stretched_console_hooks_leave_world_and_click_gate_original(self):
        gate='/* 0239799c  fld dword ptr [0x2941548] */\n    FPUSH((double)MRF32(0x2941548u));\n'
        source=gate*3+'void sub_026058f0(CPU *restrict c) {\n original();\n}\nvoid sub_0260ea80(CPU *restrict c) {\n original();\n}\n'
        result,count=wide.transform(source,0x2000000)
        self.assertEqual(count,2)
        self.assertEqual(result.count(gate),3)
        self.assertIn('WideLayout saved; wc3_wide_resolve_begin(c, &saved);',result)
        self.assertIn('wide_original_026058f0(c); TAIL_RESUME(c);\n    wc3_wide_resolve_end(&saved);',result)
        self.assertIn('int active = wc3_wide_clock_begin(c);',result)
        self.assertIn('wide_original_0260ea80(c); TAIL_RESUME(c);\n    wc3_wide_clock_end(c, active);',result)
