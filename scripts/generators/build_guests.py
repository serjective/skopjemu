#!/usr/bin/env python3
from pathlib import Path
import argparse
import subprocess
import shutil
import re
import script_paths  # noqa: F401 -- shared compiler selection
from toolchain import add_compiler_arguments, compiler_from_arguments
from generate_isa_guest import generate
from generate_system_guest import generate as generate_system
from generate_paging_guest import generate as generate_paging
from generate_fp_guest import generate as generate_fp
from generate_fp_compare_guest import generate as generate_fp_compare
from generate_fp_fused_guest import generate as generate_fp_fused
from generate_fp_round_guest import generate as generate_fp_round
from generate_fp_integer_guest import generate as generate_fp_integer
from generate_fp_precision_guest import generate as generate_fp_precision
from generate_neon_block_guest import generate as generate_neon_block
from generate_neon_route_guest import generate as generate_neon_route
from generate_neon_table_guest import generate as generate_neon_table
from generate_neon_shift_guest import generate as generate_neon_shift
from generate_simd_guest import generate as generate_simd
from generate_vector_memory_guest import generate as generate_vector_memory
from generate_integer_pairs_guest import generate as generate_integer_pairs
ROOT=Path(__file__).resolve().parents[2]
OUT=ROOT/"build/guests"
OUT.mkdir(parents=True,exist_ok=True)
parser=argparse.ArgumentParser()
add_compiler_arguments(parser)
parser.add_argument("--clang",type=Path,default=Path("/opt/homebrew/opt/llvm/bin/clang"))
parser.add_argument("--linker",default=shutil.which("ld.lld") or str(Path.home()/".homebrew/bin/ld.lld"))
args = parser.parse_args()
YUGOC = compiler_from_arguments(args, parser, ROOT)
CLANG = args.clang
LINKER=args.linker
assembly_sources = sorted((ROOT / "tests/guests").glob("*.S"))
generated_sources = [generate(), generate_system(), generate_paging(), generate_fp(),
                     *generate_fp_compare(), *generate_fp_fused(), *generate_fp_round(), *generate_fp_integer(),
                     *generate_fp_precision(), *generate_neon_block(), *generate_neon_route(), *generate_neon_table(), *generate_neon_shift(),
                     *generate_simd(), *generate_vector_memory(), *generate_integer_pairs()]
for source in [*assembly_sources, *generated_sources]:
    obj=OUT/(source.stem+".o")
    subprocess.run([str(CLANG),"--target=aarch64-none-elf","-march=armv8-a","-I",str(ROOT/"tests/guests"),"-c",str(source),"-o",str(obj)],check=True,timeout=30)
    linker_script = ROOT/"tests/guests"/("user.ld" if source.stem.startswith("user") else "virt.ld")
    subprocess.run([LINKER,"-static","-T",str(linker_script),str(obj),"-o",str(OUT/(source.stem+".elf"))],check=True,timeout=30)
    subprocess.run([str(CLANG.parent/"llvm-objcopy"),"-O","binary",str(OUT/(source.stem+".elf")),str(OUT/(source.stem+".bin"))],check=True,timeout=30)
for name in ("scalar", "monitor", "kernel"):
    for opt in (0,2):
        compiler = [str(YUGOC), "--validation-cache=off", "--target=arm64-none", "-O"+str(opt)]
        links = []
        if name == "kernel":
            user_object = OUT/("kernel_user_O"+str(opt)+".o")
            subprocess.run([*compiler, "-c", str(ROOT/"tests/guests/kernel_user.yugo"), "-o", str(user_object)], check=True, timeout=60)
            links = ["--link-object", str(user_object)]
        linker_script = ROOT/"tests/guests"/("kernel.ld" if name == "kernel" else "virt.ld")
        subprocess.run([*compiler, "--linker-script="+str(linker_script), *links, str(ROOT/"tests/guests"/(name+".yugo")), "-o", str(OUT/(name+"_O"+str(opt)+".elf"))], check=True, timeout=60)
        if name in ("monitor", "kernel"):
            # The IRQ trampoline saves GP registers. Reject generated FP/SIMD
            # until Yugolang provides a general-register-only kernel profile.
            assembly = subprocess.check_output([str(CLANG.parent/"llvm-objdump"), "-d", "--no-show-raw-insn", str(OUT/(name+"_O"+str(opt)+".elf"))], text=True, timeout=30)
            (OUT/(name+"_O"+str(opt)+".dis")).write_text(assembly)
            for line in assembly.splitlines():
                if re.match(r"^[0-9a-f]+:", line):
                    operands = line.split("//", 1)[0]
                    if re.search(r"\b(?:v[0-9]+(?:\.|\b)|[bhsdq][0-9]+\b)", operands):
                        raise RuntimeError(name+" requires FP/SIMD context support: "+line)
print("Built independent assembly and Yugolang guests")
