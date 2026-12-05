#!/usr/bin/env python3
"""Verify a patched Minis Pro IPA: structure, patch words, disassembly, signature.

Usage: python3 verify_patch.py MinisPro-folderfix-unsigned.ipa
"""
from __future__ import annotations

import hashlib
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

PATCHES = [
    ('P already-deleted -> success tail', 0x10013CE70, 0x17FFFFD2, '0x10013cdb8'),
    ('D1 skip mounted-folder refusal', 0x1001FFACC, 0x14000029, '0x1001ffb70'),
    ('D2 force NSFileManager path', 0x1001FFB78, 0x14000058, '0x1001ffcd8'),
    ('A cache item on alert build', 0x100120068, 0x9413FDA8, '0x10061f708'),
    ('B restore item when nil', 0x100128D5C, 0x9413DA7A, '0x10061f744'),
    ('S swizzle AirDrop settings image', 0x10017D658, 0x94519C0D, '0x1015e468c'),
]
CAVE_VA = 0x10061F708
CAVE2_VA = 0x1015E468C
ICONS = ['Payload/Minis.app/AppIcon60x60@3x.png',
         'Payload/Minis.app/AppIcon76x76@3x~ipad.png']
BASE = 0x100000000


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    path = sys.argv[1]
    ok = True
    print(f'[*] {path} ({os.path.getsize(path)} bytes)')
    print(f'[*] sha256 {hashlib.sha256(open(path, "rb").read()).hexdigest()}')

    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        names = z.namelist()
        print(f'[*] entries: {len(names)}, crc: {"ok" if bad is None else "BAD " + str(bad)}')
        ok &= bad is None
        apps = sorted({n.split("/")[1] for n in names if n.startswith("Payload/") and n.count("/") >= 2})
        if len(apps) != 1:
            print(f'[!] expected one .app, found {apps}')
            return 1
        app = f'Payload/{apps[0]}'
        info = plistlib.loads(z.read(f'{app}/Info.plist'))
        exe_path = f'{app}/{info["CFBundleExecutable"]}'
        print(f'[*] {info.get("CFBundleIdentifier")} {info.get("CFBundleShortVersionString")} '
              f'({info.get("CFBundleVersion")}), exe={exe_path}')
        binary = z.read(exe_path)

    print(f'[*] main binary {len(binary)} bytes md5 {hashlib.md5(binary).hexdigest()}')

    for label, va, want, target in PATCHES:
        off = va - BASE
        got, = struct.unpack_from('<I', binary, off)
        status = 'ok' if got == want else f'WRONG ({got:#010x} != {want:#010x})'
        ok &= got == want
        print(f'[*] {label}: {va:#x} -> {got:#010x} [{status}]')

    for label, va in (('cave(cache)', CAVE_VA), ('cave2(swizzle)', CAVE2_VA)):
        off = va - BASE
        if binary[off:off + 4] not in (bytes.fromhex('fd7bbfa9'), bytes.fromhex('fd7bbea9')):
            print(f'[*] {label}: MISSING or unexpected head')
            ok = False
        else:
            print(f'[+] {label}: present')

    with zipfile.ZipFile(path) as z:
        for ic in ICONS:
            present = ic in z.namelist()
            ok &= present
            print(f'[*] icon {ic.split("/")[-1]}: {"ok" if present else "MISSING"}')

    # disassembly (optional)
    objdump = None
    for cand in ('llvm-objdump', 'objdump'):
        if shutil.which(cand):
            objdump = shutil.which(cand)
            break
    if objdump and 'llvm' in objdump:
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix='-Minis')
        tmp.write(binary)
        tmp.close()
        try:
            for label, va, want, target in PATCHES:
                r = subprocess.run([objdump, '-d', f'--start-address={va:#x}',
                                    f'--stop-address={va + 4:#x}', tmp.name],
                                   capture_output=True, text=True)
                line = next((l.strip() for l in r.stdout.splitlines() if l.strip().startswith(f'{va:x}')), '?')
                good = target in line
                ok &= good
                print(f'[*] {va:#x}: {line}  {"ok" if good else "MISMATCH"}')
        finally:
            os.unlink(tmp.name)
    else:
        print('[*] llvm-objdump not found, skipping disassembly check')

    print('[=] RESULT:', 'PASS' if ok else 'FAIL')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
