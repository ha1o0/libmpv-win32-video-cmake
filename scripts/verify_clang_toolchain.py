#!/usr/bin/env python3
"""Check installed LLVM/Rust and link Windows C/C++ programs before reusing a cache."""
import argparse
import filecmp
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile


TARGETS = {"x86_64": ("x86_64", 0x8664),
           "x86_64_v3": ("x86_64", 0x8664),
           "i686": ("i686", 0x014c),
           "aarch64": ("aarch64", 0xaa64)}
LLVM_TOOLS = ("clang", "clang++", "ld.lld", "llvm-ar", "llvm-ranlib",
              "llvm-rc", "llvm-objcopy", "llvm-strip", "llvm-nm", "llvm-profdata")


def run(command, env, source=None):
    result = subprocess.run(command, env=env, input=source, capture_output=True,
                            text=True, timeout=30)
    if result.returncode:
        raise ValueError("{} failed: {}".format(command[0],
                         (result.stderr or result.stdout).strip()[-2000:]))


def environment(root):
    env = dict(os.environ)
    env["RUSTUP_HOME"] = str(root / "install_rustup/.rustup")
    env["CARGO_HOME"] = str(root / "install_rustup/.cargo")
    env["PATH"] = str(root / "bin") + os.pathsep + env.get("PATH", "")
    return env


def check_root(workspace):
    root = workspace / "clang_root"
    programs = [root / "bin" / name for name in LLVM_TOOLS]
    for program in programs:
        if not program.is_file() or not os.access(program, os.X_OK):
            raise ValueError("Missing executable: {}".format(program))
    env = environment(root)
    for program in (root / "bin/clang", root / "bin/ld.lld"):
        run([str(program), "--version"], env)
    # LLVM's multicall driver can print its version after a ZIP restore even
    # though flattened aliases break out-of-process -cc1/-cc1as invocations.
    with tempfile.TemporaryDirectory(prefix="mpv-llvm-assembly-check-") as temp:
        output = Path(temp) / "assembly.obj"
        run([str(root / "bin/clang"), "--target=x86_64-pc-windows-gnu",
             "--sysroot=" + str(root), "-x", "assembler-with-cpp", "-c", "-",
             "-o", str(output)], env, ".text\n.globl llvm_cache_probe\nllvm_cache_probe:\n nop\n")
        if not output.is_file() or not output.stat().st_size:
            raise ValueError("LLVM did not produce the Windows assembly object")


def check_rust(workspace):
    root = workspace / "clang_root"
    for name in ("cargo", "rustc"):
        program = root / "install_rustup/.cargo/bin" / name
        if not program.is_file() or not os.access(program, os.X_OK):
            raise ValueError("Missing executable: {}".format(program))
        run([str(program), "--version"], environment(root))


def check_target(workspace, target):
    cpu, machine = TARGETS[target]
    root = workspace / "clang_root"
    sysroot = workspace / ("build_" + target) / (target + "-w64-mingw32")
    for name in ("include/_mingw.h", "lib/libmingw32.a", "lib/libucrt.a",
                 "lib/libc++.a", "lib/libc++abi.a", "lib/libunwind.a"):
        if not (sysroot / name).is_file():
            raise ValueError("Missing target runtime: {}".format(sysroot / name))
    # Use the native drivers with an explicit sysroot. Cached architecture
    # wrappers can still point to the last x86_64/x86_64_v3 job's sysroot.
    flags = ["--target=" + cpu + "-pc-windows-gnu", "--sysroot=" + str(sysroot),
             "-fuse-ld=lld", "--ld-path=" + str(root / "bin/ld.lld"),
             "-rtlib=compiler-rt", "-O0"]
    if target == "x86_64_v3":
        flags += ["-march=x86-64-v3"]
    with tempfile.TemporaryDirectory(prefix="mpv-toolchain-check-") as temp:
        for compiler, language, source, extra in (
            ("clang", "c", "#include <windows.h>\nint main(void) { return GetCurrentProcessId() == 0; }\n", []),
            ("clang++", "c++", "#include <iostream>\nint main() { std::cout << 1; return 0; }\n",
             ["-stdlib=libc++", "-lc++abi", "-pthread"]),
        ):
            output = Path(temp) / (language + ".exe")
            run([str(root / "bin" / compiler), *flags, "-x", language, "-",
                 "-o", str(output), *extra], environment(root), source)
            data = output.read_bytes()
            pe = struct.unpack_from("<I", data, 0x3c)[0] if len(data) >= 64 else 0
            if (data[:2] != b"MZ" or pe < 64 or len(data) < pe + 6 or
                    data[pe:pe + 4] != b"PE\0\0" or
                    struct.unpack_from("<H", data, pe + 4)[0] != machine):
                raise ValueError("{} did not produce a {} Windows executable".format(compiler, target))


def inspect(workspace, targets):
    state = {"root_ready": False, "rust_ready": False}
    try:
        check_root(workspace)
        state["root_ready"] = True
        print("Installed LLVM is usable.")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("Incomplete clang root: {}".format(error))
    try:
        check_rust(workspace)
        state["rust_ready"] = True
        print("Installed Rust is usable.")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("Incomplete Rust toolchain: {}".format(error))
    # Cold LLVM builds use x86_64 for PGO training even when only another
    # architecture was requested.
    checked = list(dict.fromkeys([*targets, *([] if state["root_ready"] else ["x86_64"])]))
    for target in checked:
        state[target + "_ready"] = False
        if state["root_ready"]:
            try:
                check_target(workspace, target)
                state[target + "_ready"] = True
                print("{} C and C++ link checks passed.".format(target))
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                print("Incomplete {} toolchain: {}".format(target, error))
    return state


def discard_incomplete(workspace, state):
    # Only CI's installed toolchains and their completion stamps are removed.
    # Downloaded source repositories and complete caches remain reusable.
    if not state["root_ready"]:
        shutil.rmtree(workspace / "clang_root", ignore_errors=True)
    if not state["rust_ready"]:
        shutil.rmtree(workspace / "clang_root/install_rustup", ignore_errors=True)
        shutil.rmtree(workspace / "build_x86_64/toolchain/rustup-prefix", ignore_errors=True)
    for target in TARGETS:
        if target + "_ready" in state and not state[target + "_ready"]:
            build = workspace / ("build_" + target)
            for name in ("toolchain", "packages", target + "-w64-mingw32"):
                shutil.rmtree(build / name, ignore_errors=True)


def restore_artifact(workspace):
    root = workspace / "clang_root"
    driver = root / "bin/llvm"
    for program in (root / "bin").iterdir():
        if not program.is_file():
            continue
        program.chmod(program.stat().st_mode | 0o111)
        # Restore only byte-identical copies of the multicall driver. Real
        # standalone binaries and generated architecture wrappers are kept.
        if (driver.is_file() and program != driver and not program.is_symlink()
                and filecmp.cmp(driver, program, shallow=False)):
            program.unlink()
            program.symlink_to("llvm")
            print("Restored LLVM tool alias: {} -> llvm".format(program.name))
    rust = root / "install_rustup"
    for folder in [rust / ".cargo/bin", *(rust / ".rustup/toolchains").glob("*/bin")]:
        if folder.is_dir():
            for program in folder.iterdir():
                if program.is_file():
                    program.chmod(program.stat().st_mode | 0o111)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--targets", default='["x86_64"]')
    parser.add_argument("--root-only", action="store_true")
    parser.add_argument("--inspect", action="store_true", help="Report cache readiness without failing")
    parser.add_argument("--discard-incomplete", action="store_true")
    parser.add_argument("--restore-artifact", action="store_true",
                        help="Restore executable permissions and flattened LLVM tool aliases")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    try:
        targets = json.loads(args.targets)
        if (not isinstance(targets, list) or not targets or
                any(not isinstance(target, str) or target not in TARGETS for target in targets)):
            raise ValueError("Expected a nonempty JSON array of supported clang targets")
    except (ValueError, TypeError) as error:
        parser.error(str(error))
    workspace = args.workspace.resolve()
    if args.restore_artifact:
        restore_artifact(workspace)
        return 0
    state = inspect(workspace, [] if args.root_only else targets)
    if args.root_only:
        state = {key: state[key] for key in ("root_ready", "rust_ready")}
    if args.github_output:
        with args.github_output.open("a") as output:
            for name, ready in state.items():
                output.write("{}={}\n".format(name, str(ready).lower()))
    if args.discard_incomplete:
        discard_incomplete(workspace, state)
    if not args.inspect and not all(state.values()):
        print("Run the llvm toolchain workflow on this branch to rebuild the incomplete cache.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
