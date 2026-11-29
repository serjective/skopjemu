#!/usr/bin/env python3
"""Probe inbox UAC2 playback on an already prepared, logged-in Windows desktop.

Uses input-session-test, an ephemeral disk overlay, copied variables/TPM state,
and a loopback-only HTTP endpoint for the guest's diagnostic report and WAV.
No driver installation, guest security changes, or persistent disk writes.
"""
import argparse
import base64
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import shutil
import threading
import time
import wave

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from probe_windows_setup import Probe, LETTER_FIRST, DIGIT_FIRST
from test_input import InputGuest, KEY, ENTER, LEFT_SHIFT, STOP
from test_tpm_backend import Sidecar


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'vm', 'swtpm', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--boot-seconds', type=int, default=90)
    login = parser.add_mutually_exclusive_group(required=True)
    login.add_argument('--autologin', action='store_true', help='fixture is already configured to enter the desktop automatically')
    login.add_argument('--passwordless-login', action='store_true', help='fixture account has no password; dismiss lock and sign-in screens with Enter')
    args = parser.parse_args()
    assert 1 <= args.seconds <= 600
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    work = args.vm.resolve()
    shutil.copyfile(work / 'vars.fd', output / 'vars.fd')
    shutil.copytree(work / 'tpm', output / 'tpm', ignore=lambda directory, names:
                    [name for name in names if not name.endswith('.permall') and not (Path(directory) / name).is_dir()])
    wav = io.BytesIO()
    with wave.open(wav, 'wb') as writer:
        writer.setnchannels(2)
        writer.setsampwidth(2)
        writer.setframerate(48000)
        writer.writeframes(bytes(48000 * 4 * args.seconds))  # silence; no listening claim
    report_ready, playback_done = threading.Event(), threading.Event()
    server = ThreadingHTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)
    url = f'http://10.0.2.2:{server.server_port}'  # libslirp host gateway maps to loopback
    powershell = f"""
$ErrorActionPreference = 'Stop'
try {{
  $devices = @(Get-CimInstance Win32_SoundDevice | Select-Object Name,Status,PNPDeviceID)
  $drivers = @(Get-CimInstance Win32_PnPSignedDriver | Where-Object {{ $_.DeviceName -like '*Skopjemu*Audio*' }} | Select-Object DeviceName,DriverProviderName,DriverVersion,InfName)
  Invoke-WebRequest -UseBasicParsing -Uri '{url}/report' -Method Post -Body (@{{devices=$devices;drivers=$drivers}} | ConvertTo-Json -Depth 4) | Out-Null
  $file = Join-Path $env:TEMP 'skopjemu-audio.wav'
  (New-Object Net.WebClient).DownloadFile('{url}/audio.wav', $file)
  $player = New-Object System.Media.SoundPlayer $file
  $player.PlaySync()
  Invoke-WebRequest -UseBasicParsing -Uri '{url}/done' -Method Post -Body 'played' | Out-Null
}} catch {{
  Invoke-WebRequest -UseBasicParsing -Uri '{url}/error' -Method Post -Body $_.ToString() | Out-Null
}}
"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            data = powershell.encode() if self.path == '/probe' else wav.getvalue()
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 <= size <= 65536:
                self.send_error(413)
                return
            data = self.rfile.read(size)
            if self.path in ('/report', '/done', '/error'):
                (output / (self.path[1:] + '.txt')).write_bytes(data)
                if self.path == '/report':
                    report_ready.set()
                else:
                    playback_done.set()
            self.send_response(200)
            self.end_headers()

    server.RequestHandlerClass = Handler
    with ExitStack() as resources:
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        # Even a failed screenshot, guest assertion or shutdown must release the
        # VM, TPM sidecar and HTTP listener before propagating the failure.
        resources.callback(server.server_close)
        resources.callback(server_thread.join)
        resources.callback(server.shutdown)
        sidecar = Sidecar(args.swtpm, output / 'tpm')
        resources.callback(sidecar.close)
        command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', '4', '--pmu', 'cycles',
                   '--ram-mib', '4096', '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(output / 'vars.fd'),
                   '--disk', str(work / 'system.raw'), '--disk-ephemeral', '--disk-interface', 'nvme',
                   '--display', 'headless', '--gpu', 'ramfb', '--usb', '--net', 'user', '--audio', 'host',
                   '--tpm-swtpm', str(sidecar.data), '--tpm-control', str(sidecar.control),
                   '--screenshot', str(output / 'current.ppm'), '--timeout-ms', str((args.seconds + 600) * 1000)]
        guest = InputGuest(command)
        resources.callback(guest.close)
        probe = Probe(guest, output)
        try:
            probe.wait(args.boot_seconds)
            if args.passwordless_login:
                guest.press(ENTER)
                probe.wait(2)
                guest.press(ENTER)
                probe.wait(15)
            probe.capture('desktop')
            # Ctrl-Esc opens Start without adding test-only host keycode mappings.
            guest.operation(KEY, 7, 1)  # left Control
            guest.press(11)  # Escape
            guest.operation(KEY, 7, 0)
            probe.wait(1)
            bootstrap = f"iex (New-Object Net.WebClient).DownloadString('{url}/probe')"
            encoded = base64.b64encode(bootstrap.encode('utf-16le')).decode()
            text = 'powershell -noprofile -encodedcommand ' + encoded
            for character in text:
                shifted = character.isupper() or character == '+'
                char = character.lower()
                if 'a' <= char <= 'z':
                    key = LETTER_FIRST + ord(char) - ord('a')
                elif char.isdigit():
                    key = DIGIT_FIRST + int(char)
                else:
                    key = {' ': 12, '-': 15, '/': 16, '=': 20, '+': 20}[char]
                if shifted:
                    guest.operation(KEY, LEFT_SHIFT, 1)
                guest.press(key)
                if shifted:
                    guest.operation(KEY, LEFT_SHIFT, 0)
                probe.wait(0.03)
            guest.press(ENTER)
            deadline = time.monotonic() + args.seconds + 120
            while not playback_done.is_set():
                probe.wait(0.1)
                assert time.monotonic() < deadline, 'guest probe did not report; inspect desktop capture'
            probe.capture('result')
            assert not (output / 'error.txt').exists(), (output / 'error.txt').read_text()
            assert report_ready.is_set() and (output / 'done.txt').read_text() == 'played'
            report = json.loads((output / 'report.txt').read_text())
            assert any('Skopjemu' in item['Name'] and item['Status'] == 'OK' for item in report['devices']), report
            assert any(item['DriverProviderName'] == 'Microsoft' for item in report['drivers']), report
            print('Windows inbox audio enumeration and SoundPlayer completion passed:', output, flush=True)
        finally:
            if guest.process.poll() is None:
                probe.capture('final')
                guest.operation(STOP)
                guest.finish()
            (output / 'serial.log').write_bytes(guest.stdout)
            (output / 'diagnostics.log').write_bytes(guest.stderr)


if __name__ == '__main__':
    main()
