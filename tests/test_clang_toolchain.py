"""Regression checks for empty CI caches and independently missing LLVM/Rust/sysroots."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/verify_clang_toolchain.py"
spec = importlib.util.spec_from_file_location("clang_toolchain", SCRIPT)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class ClangToolchainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mpv clang cache ")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.root = self.workspace / "clang_root"
        self.driver = self.workspace / "driver"
        self.driver.write_text("#!" + sys.executable + "\n" + '''
import pathlib, struct, sys
if '--version' in sys.argv:
    print('installed tool')
    raise SystemExit(0)
sysroot = pathlib.Path(next(arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--sysroot=')))
if (sysroot / 'broken-linker').exists():
    print('cannot find CRT library', file=sys.stderr)
    raise SystemExit(1)
if 'assembler-with-cpp' in sys.argv and (sysroot / 'broken-assembly').exists():
    print('unknown argument: -cc1', file=sys.stderr)
    raise SystemExit(1)
cpu = next(arg.split('=', 1)[1].split('-')[0] for arg in sys.argv if arg.startswith('--target='))
machine = {'x86_64': 0x8664, 'i686': 0x014c, 'aarch64': 0xaa64}[cpu]
if (sysroot / 'wrong-architecture').exists():
    machine = 0x014c if machine != 0x014c else 0x8664
data = bytearray(70)
data[:2] = b'MZ'
struct.pack_into('<I', data, 0x3c, 64)
data[64:68] = b'PE\\0\\0'
struct.pack_into('<H', data, 68, machine)
pathlib.Path(sys.argv[sys.argv.index('-o') + 1]).write_bytes(data)
''')
        self.driver.chmod(0o755)

    def root_fixture(self, rust=True):
        for name in checker.LLVM_TOOLS:
            self.install_driver(self.root / "bin" / name)
        if rust:
            for name in ("cargo", "rustc"):
                self.install_driver(self.root / "install_rustup/.cargo/bin" / name)

    def install_driver(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.driver, path)
        path.chmod(0o755)

    def target_fixture(self, target="x86_64"):
        build = self.workspace / ("build_" + target)
        sysroot = build / (target + "-w64-mingw32")
        for name in ("include/_mingw.h", "lib/libmingw32.a", "lib/libucrt.a",
                     "lib/libc++.a", "lib/libc++abi.a", "lib/libunwind.a"):
            path = sysroot / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("cached runtime")
        for name in ("toolchain", "packages"):
            (build / name).mkdir(exist_ok=True)
            (build / name / "completed-stamp").touch()
        return sysroot

    def inspect(self, targets=("x86_64",)):
        with contextlib.redirect_stdout(io.StringIO()):
            return checker.inspect(self.workspace, targets)

    def test_wrapper_only_cache_cannot_skip_llvm_build(self):
        self.install_driver(self.root / "bin/x86_64-w64-mingw32-gcc")
        self.target_fixture()
        state = self.inspect()
        self.assertFalse(state["root_ready"])
        self.assertFalse(state["x86_64_ready"])

    def test_missing_rust_does_not_force_rebuilding_healthy_llvm(self):
        self.root_fixture(rust=False)
        self.target_fixture()
        state = self.inspect()
        self.assertTrue(state["root_ready"])
        self.assertFalse(state["rust_ready"])
        self.assertTrue(state["x86_64_ready"])

    def test_installed_rust_must_run(self):
        self.root_fixture()
        (self.root / "install_rustup/.cargo/bin/cargo").write_text("#!/bin/sh\nexit 1\n")
        self.assertFalse(self.inspect()["rust_ready"])

    def test_version_success_does_not_hide_broken_assembly(self):
        self.root_fixture()
        (self.root / "broken-assembly").touch()
        self.assertFalse(self.inspect()["root_ready"])

    def test_zip_restore_recovers_multicall_aliases_and_preserves_wrappers(self):
        self.root_fixture()
        driver = self.root / "bin/llvm"
        shutil.copyfile(self.driver, driver)
        wrapper = self.root / "bin/x86_64-w64-mingw32-gcc"
        wrapper.write_text("#!/bin/sh\nexec clang --target=x86_64-pc-windows-gnu \"$@\"\n")
        original = wrapper.read_bytes()
        for program in (self.root / "bin").iterdir():
            program.chmod(0o644)
        with contextlib.redirect_stdout(io.StringIO()):
            checker.restore_artifact(self.workspace)
        self.assertTrue((self.root / "bin/clang").is_symlink())
        self.assertEqual((self.root / "bin/clang").resolve(), driver.resolve())
        self.assertTrue(os.access(driver, os.X_OK))
        self.assertFalse(wrapper.is_symlink())
        self.assertEqual(wrapper.read_bytes(), original)
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertTrue(self.inspect()["root_ready"])

    def test_all_supported_targets_link_for_the_expected_pe_architecture(self):
        self.root_fixture()
        for target in checker.TARGETS:
            self.target_fixture(target)
        self.assertTrue(all(self.inspect(tuple(checker.TARGETS)).values()))

    def test_successful_driver_with_wrong_architecture_is_rejected(self):
        self.root_fixture()
        (self.target_fixture() / "wrong-architecture").touch()
        self.assertFalse(self.inspect()["x86_64_ready"])

    def test_runtime_link_failure_is_rejected(self):
        self.root_fixture()
        (self.target_fixture() / "broken-linker").touch()
        self.assertFalse(self.inspect()["x86_64_ready"])

    def test_partial_sysroot_is_rejected(self):
        self.root_fixture()
        (self.target_fixture() / "lib/libc++abi.a").unlink()
        self.assertFalse(self.inspect()["x86_64_ready"])

    def test_discard_preserves_complete_caches_and_downloaded_sources(self):
        self.root_fixture()
        complete = self.target_fixture()
        partial = self.target_fixture("aarch64")
        (partial / "lib/libc++.a").unlink()
        source = self.workspace / "src_packages/mpv"
        source.mkdir(parents=True)
        (source / "keep.c").write_text("source")
        state = self.inspect(("x86_64", "aarch64"))
        checker.discard_incomplete(self.workspace, state)
        self.assertTrue((self.root / "bin/clang").is_file())
        self.assertTrue(complete.is_dir())
        self.assertTrue((self.workspace / "build_x86_64/packages/completed-stamp").is_file())
        self.assertTrue((source / "keep.c").is_file())
        self.assertFalse(partial.exists())
        self.assertFalse((self.workspace / "build_aarch64/toolchain").exists())

    def test_cold_non_x86_build_also_invalidates_the_pgo_training_target(self):
        self.target_fixture()
        self.target_fixture("aarch64")
        state = self.inspect(("aarch64",))
        self.assertFalse(state["x86_64_ready"])
        checker.discard_incomplete(self.workspace, state)
        self.assertFalse((self.workspace / "build_x86_64/toolchain").exists())

    def test_cli_inspection_reports_false_without_modifying_partial_cache(self):
        self.install_driver(self.root / "bin/x86_64-w64-mingw32-gcc")
        output = self.workspace / "github-output"
        command = [sys.executable, str(SCRIPT), "--workspace", str(self.workspace),
                   "--github-output", str(output)]
        result = subprocess.run([*command, "--inspect"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("root_ready=false", output.read_text())
        self.assertTrue(self.root.is_dir())
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Run the llvm toolchain workflow", result.stdout)

    def test_invalid_targets_cannot_select_paths_for_cleanup(self):
        self.root_fixture()
        result = subprocess.run([sys.executable, str(SCRIPT), "--workspace", str(self.workspace),
                                 "--targets", json.dumps(["../clang_root"]),
                                 "--inspect", "--discard-incomplete"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertTrue((self.root / "bin/clang").is_file())


if __name__ == "__main__":
    unittest.main()
