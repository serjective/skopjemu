#!/usr/bin/env python3
import argparse, json, os, pty, select, signal, struct, subprocess, tempfile, termios, time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
p=argparse.ArgumentParser(); p.add_argument("--binary",type=Path,required=True); args=p.parse_args()
binary=str(args.binary.resolve()); results=[]
def record(name):
    results.append(name); print(name+" PASS",flush=True)
def command(backend,guest):
    return [binary,"--backend",backend,"--image",str(guest),"--timeout-ms","5000"]
def tree(blob, pmu=False):
    header=struct.unpack_from(">10I",blob)
    magic,total,structure,strings,reserve,version,compatible,cpu,ns,nst=header
    assert magic==0xd00dfeed and total==len(blob) and version==17 and compatible==16 and cpu==0
    assert reserve==40 and structure>=reserve+32 and strings>=structure+nst and strings+ns==total
    assert struct.unpack_from(">4Q",blob,reserve)==(0x40000000,65536,0,0)
    names=blob[strings:strings+ns]; at=structure; stack=[]; nodes={}
    while at < structure+nst:
        token=struct.unpack_from(">I",blob,at)[0]; at+=4
        if token==1:
            end=blob.index(0,at); stack.append(blob[at:end].decode()); at=(end+4)&~3
            nodes["/".join(stack)]={}
        elif token==2: stack.pop()
        elif token==3:
            count,offset=struct.unpack_from(">II",blob,at); at+=8
            assert offset<len(names) and at+count<=structure+nst
            name=names[offset:names.index(0,offset)].decode()
            nodes["/".join(stack)][name]=blob[at:at+count]; at=(at+count+3)&~3
        elif token==9:
            assert not stack and at==structure+nst; break
        else: raise AssertionError("invalid FDT token")
    assert nodes[""]["compatible"]==b"skopjemu,virt-aarch64-v1\0"
    assert struct.unpack(">4I",nodes["/memory@40000000"]["reg"])==(0,0x40000000,0,67108864)
    assert nodes["/chosen"]["stdout-path"]==b"/pl011@9000000\0"
    assert struct.unpack(">3I",nodes["/pl011@9000000"]["interrupts"])==(0,1,4)
    rtc = nodes["/rtc@9010000"]
    assert rtc["compatible"] == b"arm,pl031\0arm,primecell\0"
    assert struct.unpack(">4I", rtc["reg"]) == (0, 0x09010000, 0, 4096)
    assert struct.unpack(">3I", rtc["interrupts"]) == (0, 2, 4) # SPI 2, level high
    assert rtc["clocks"] == struct.pack(">I", 2) and rtc["clock-names"] == b"apb_pclk\0"
    assert struct.unpack(">8I",nodes["/intc@8000000"]["reg"])==(0,0x8000000,0,0x10000,0,0x80a0000,0,0x20000)
    assert nodes["/timer"]["compatible"]==b"skopjemu,virtual-timer-v1\0"
    assert struct.unpack(">3I",nodes["/timer"]["interrupts"])==(1,11,4)
    assert nodes["/psci"]["method"]==b"smc\0"
    if pmu:
        assert nodes["/pmu"]["compatible"] == b"arm,armv8-pmuv3\0"
        assert struct.unpack(">3I", nodes["/pmu"]["interrupts"]) == (1, 7, 4) # PPI7, level high
    else:
        assert "/pmu" not in nodes
    return nodes
blobs=[]
for backend in ("interp","jit","hvf"):
    out=subprocess.run(command(backend,ROOT/"build/guests/dtb.elf"),input=b"",capture_output=True,timeout=10)
    assert out.returncode==0 and not out.stderr, out.stderr
    tree(out.stdout); blobs.append(out.stdout); record(backend+" DTB")
    out=subprocess.run(command(backend,ROOT/"build/guests/uart_irq.elf"),input=b"\x01",capture_output=True,timeout=10)
    assert out.returncode==0 and out.stdout==b"\x01\n" and not out.stderr
    record(backend+" binary pipe")
    master,slave=pty.openpty(); before=termios.tcgetattr(slave)
    process=subprocess.Popen(command(backend,ROOT/"build/guests/spin.elf"),stdin=slave,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    observed=b""
    def wait_message(message):
        global observed
        deadline=time.monotonic()+3
        while message not in observed and time.monotonic()<deadline:
            ready,_,_=select.select([process.stderr],[],[],0.1)
            if ready:
                data=os.read(process.stderr.fileno(),4096)
                assert data, (message,observed,process.poll())
                observed+=data
        assert message in observed, (message,observed)
    try:
        wait_message(b"Skopjemu:")
        assert termios.tcgetattr(slave)!=before
        os.write(master,b"\x01p"); wait_message(b"Paused")
        os.write(master,b"\x01p"); wait_message(b"Running")
        os.write(master,b"\x01r"); wait_message(b"Reset requested")
        os.write(master,b"\x01x")
        stdout,stderr=process.communicate(timeout=3)
        assert process.returncode==0 and not stdout
        after=termios.tcgetattr(slave)
        # Darwin sets PENDIN while returning queued input to canonical processing.
        after[3] &= ~termios.PENDIN; before[3] &= ~termios.PENDIN
        assert after==before, ("terminal settings were not restored",before,after)
        assert b"\r" not in observed+stderr, "piped stderr must keep exact LF line endings"
        record(backend+" TTY pause/resume/reset/quit/restore")
    finally:
        if process.poll() is None: process.kill(); process.wait()
        os.close(master); os.close(slave)
    process=subprocess.Popen(command(backend,ROOT/"build/guests/spin.elf"),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    time.sleep(0.1); process.send_signal(signal.SIGTERM)
    stdout,stderr=process.communicate(timeout=3)
    assert process.returncode==0 and not stdout and not stderr
    record(backend+" SIGTERM cleanup")
assert all(blob == blobs[0] for blob in blobs); record("identical DTBs")
# Raw serial mode clears OPOST on the terminal that stdin and stderr share, so the
# pty no longer turns LF into CR LF. Messages printed while raw (pause/resume)
# must supply their own CR, or successive diagnostics staircase across the screen.
master,slave=pty.openpty()
process=subprocess.Popen(command("interp",ROOT/"build/guests/spin.elf"),stdin=slave,stdout=subprocess.PIPE,stderr=slave)
terminal_output=b""
def wait_terminal(message):
    global terminal_output
    deadline=time.monotonic()+3
    while message+b"\n" not in terminal_output and message+b"\r\n" not in terminal_output:
        assert time.monotonic()<deadline, (message,terminal_output,process.poll())
        ready,_,_=select.select([master],[],[],0.1)
        if ready: terminal_output+=os.read(master,4096)
try:
    wait_terminal(b"Ctrl-A u opens USB media controls.") # end of the interactive banner
    assert not termios.tcgetattr(slave)[1] & termios.OPOST # the emulator owns raw mode now
    os.write(master,b"\x01p"); wait_terminal(b"Paused")
    os.write(master,b"\x01p"); wait_terminal(b"Running")
    os.write(master,b"\x01x")
    process.communicate(timeout=3)
    assert process.returncode==0
    for message in (b"Paused",b"Running"):
        assert message+b"\r\n" in terminal_output, (message,terminal_output)
    record("raw TTY diagnostics end with CR LF")
finally:
    if process.poll() is None: process.kill(); process.wait()
    os.close(master); os.close(slave)
out = subprocess.run([*command("interp", ROOT/"build/guests/dtb.elf"), "--pmu", "virtual"],
                     input=b"", capture_output=True, timeout=10)
assert out.returncode == 0 and not out.stderr, out.stderr
tree(out.stdout, pmu=True); record("virtual PMU DTB wiring")
out = subprocess.run([*command("hvf", ROOT/"build/guests/dtb.elf"), "--pmu", "cycles"],
                     input=b"", capture_output=True, timeout=10)
assert out.returncode == 0 and not out.stderr, out.stderr
tree(out.stdout); record("elapsed cycle mode does not advertise a PMUv3 DT node")
# Mutate independently assembled ELF headers to exercise loader rejection before execution.
original=(ROOT/"build/guests/serial.elf").read_bytes(); ph=struct.unpack_from("<Q",original,32)[0]
mutations=[("wrong arch",18,"<H",62),("dynamic",16,"<H",3),
 ("table overflow",32,"<Q",2**64-1),("too many segments",56,"<H",129),
 ("unaligned entry",24,"<Q",0x40080001),("reserved DTB",ph+24,"<Q",0x40000000),
 ("segment overflow",ph+40,"<Q",2**64-1),("file overflow",ph+32,"<Q",2**64-1),
 ("bad alignment",ph+48,"<Q",3),("non executable entry",ph+4,"<I",4)]
with tempfile.TemporaryDirectory(prefix="skopjemu-loader-") as folder:
    for name,offset,fmt,value in mutations:
        blob=bytearray(original); struct.pack_into(fmt,blob,offset,value)
        path=Path(folder)/"invalid.elf"; path.write_bytes(blob)
        out=subprocess.run(command("interp",path),input=b"",capture_output=True,timeout=10)
        assert out.returncode==1 and not out.stdout and out.stderr,(name,out)
        record("ELF rejects "+name)
(ROOT/"build"/(args.binary.parent.name+"-host-tests.json")).write_text(json.dumps(results,indent=2)+"\n")
