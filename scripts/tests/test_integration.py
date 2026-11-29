#!/usr/bin/env python3
import argparse,json,subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
p=argparse.ArgumentParser();p.add_argument("--binary",type=Path,default=ROOT/"build/debug/skopjemu-aarch64");args=p.parse_args()
results=[]
cases=[("pmu_absent.elf",b"U\n",0),("serial.elf",b"Skopje 67\n",0),("serial.bin",b"Skopje 67\n",0),("timer.elf",b"T\n",0),("physical_timer.elf",b"P\n",0),("wfi_pending.elf",b"W\n",0),("scalar_O0.elf",b"Y\n",0),("scalar_O2.elf",b"Y\n",0),("uart_irq.elf",b"K\n",0),("fault.elf",b"",1),("unsupported.elf",b"",1),("spin.elf",b"",124)]
for backend in ("interp","jit","hvf"):
 for guest,expected,code in cases:
  command=[str(args.binary.resolve()),"--backend",backend,"--image",str(ROOT/"build/guests"/guest),"--timeout-ms","200" if guest=="spin.elf" else "5000"]
  try:
   out=subprocess.run(command,input=b"K" if guest=="uart_irq.elf" else b"",capture_output=True,timeout=15)
   ok=out.returncode==code and out.stdout==expected
   if guest=="spin.elf": ok=ok and b"timed out" in out.stderr
   if guest=="fault.elf": ok=ok and b"Guest PC: 0x0000000000000200" in out.stderr
   if guest=='unsupported.elf': ok=ok and (b'unsupported AArch64 instruction' in out.stderr if backend!='hvf' else b'Guest PC: 0x0000000000000200' in out.stderr)
   if code==0: ok=ok and not out.stderr
   result={"backend":backend,"guest":guest,"ok":ok,"code":out.returncode,"stdout":out.stdout.decode(errors="replace"),"stderr":out.stderr.decode(errors="replace")}
  except subprocess.TimeoutExpired:
   result={"backend":backend,"guest":guest,"ok":False,"error":"supervisor timeout"}
  results.append(result); print(json.dumps(result),flush=True)
(ROOT/"build"/(args.binary.parent.name+"-integration.json")).write_text(json.dumps(results,indent=2)+"\n")
raise SystemExit(0 if all(r["ok"] for r in results) else 1)
