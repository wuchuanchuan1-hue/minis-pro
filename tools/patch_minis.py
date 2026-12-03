#!/usr/bin/env python3
"""Patch Minis Pro (com.openminis.app) so deleting a workspace folder takes effect.

Applies two 4-byte instruction patches to the main Mach-O and repacks the IPA.

  1. G  0x100128D5C   b.ne 0x100128D7C  ->  b 0x100128D7C
     The FileBrowser delete button action sets a "busy" flag with a get-and-set
     and bails out whenever the old value was already 1.  The flag is never
     cleared on the normal path, so after the first delete every later tap only
     writes a trace log and returns - no delete, no refresh ("nothing happens").

  2. P  0x10013CE70   cbz x21, 0x10013CDB8  ->  b 0x10013CDB8
     For directory items the delete closure first removes
     resolvingSymlinksInPath(url) (that call already deletes the folder with all
     its contents and discards its error).  The follow-up check
     fileExistsAtPath() is therefore false, the code tries to delete again and
     the second removeItem fails with ENOENT.  That error branch skips the
     cloud-delete queue entry and the list refresh, so the UI keeps showing the
     folder although it is already gone - "folder delete has no effect".
     Treating "already gone" as success sends execution to the normal success
     tail instead.

Both patch sites are located by a 48-byte signature, never by hard-coded file
offsets, and the tool refuses to patch when a signature is missing or ambiguous.

Usage:
    python3 patch_minis.py --input Minis-unsigned.ipa --output Minis-fixed.ipa
    python3 patch_minis.py --input ... --output ... --entitlements ent.plist
    python3 patch_minis.py --input ... --output ... --no-sign
    python3 patch_minis.py --binary Payload/Minis.app/Minis --in-place
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

IMAGE_BASE = 0x100000000

# Known-good build 60 main binary (sanity check only, signature matching is authoritative)
KNOWN_MD5 = {
    # 官方 Minis-unsigned.ipa 的主二进制（无 LC_CODE_SIGNATURE）
    '76514e5152f668c4e4ee8b537e45072d': 'Minis Pro 1.8.0 build 60 (Minis-unsigned.ipa payload)',
    # 同一二进制的 ldid 签名版（TrollStore 包里的形态）
    'ddf78b51daa76f3dea59343d284766d5': 'Minis Pro 1.8.0 build 60 (signed by ldid)',
}

PATCHES = [
    {
        'label': 'G busy-flag guard bypass',
        'va': 0x100128D5C,
        'orig': 0x54000101,   # b.ne 0x100128D7C
        'new': 0x14000008,    # b    0x100128D7C
        # 16 bytes before .. 16 bytes after the patched word
        'sig': '21008052e20318aa00013fd61f04007101010054e12602b021800a91424501b0',
    },
    {
        'label': 'P already-deleted -> success tail',
        'va': 0x10013CE70,
        'orig': 0xB4FFFA55,   # cbz x21, 0x10013CDB8
        'new': 0x17FFFFD2,    # b   0x10013CDB8
        'sig': 'c81680b95403088be00314aa0b0b039455faffb4e00319aae10317aa00033fd6',
    },
]
SIG_WORD_OFF = 16


def die(msg: str) -> None:
    print(f'error: {msg}', file=sys.stderr)
    sys.exit(1)


def apply_patches(buf: bytearray, name: str = 'Minis') -> list[tuple[int, int, int]]:
    applied = []
    for p in PATCHES:
        sig = bytes.fromhex(p['sig'])
        hits = []
        start = 0
        while True:
            i = buf.find(sig, start)
            if i < 0:
                break
            hits.append(i)
            start = i + 1
        if not hits:
            die(f'{name}: signature not found for {p["label"]} (wrong build?)')
        if len(hits) > 1:
            die(f'{name}: signature for {p["label"]} is ambiguous ({len(hits)} hits)')
        off = hits[0] + SIG_WORD_OFF
        got, = struct.unpack_from('<I', buf, off)
        if got == p['new']:
            print(f'  = {p["label"]}: already patched at file offset {off:#x}')
            applied.append((off, got, got))
            continue
        if got != p['orig']:
            die(f'{name}: unexpected word {got:#010x} at {off:#x} for {p["label"]}')
        struct.pack_into('<I', buf, off, p['new'])
        applied.append((off, p['orig'], p['new']))
        print(f'  + {p["label"]}: file offset {off:#x}  '
              f'{p["orig"]:#010x} -> {p["new"]:#010x} (va {p["va"]:#x})')
    return applied


def sign_binary(path: str, entitlements: str | None) -> None:
    ldid = shutil.which('ldid')
    if ldid:
        cmd = [ldid]
        if entitlements and os.path.exists(entitlements):
            cmd.append(f'-S{entitlements}')
        cmd.append(path)
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            die(f'ldid failed: {r.stderr.strip()}')
        print(f'  signed with ldid{" + entitlements" if entitlements else ""}')
        return
    codesign = shutil.which('codesign')
    if codesign:
        cmd = [codesign, '--force', '--sign', '-', '--timestamp=none']
        if entitlements and os.path.exists(entitlements):
            cmd += ['--entitlements', entitlements]
        cmd.append(path)
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            die(f'codesign failed: {r.stderr.strip()}')
        print('  signed ad-hoc with codesign')
        return
    print('  warning: neither ldid nor codesign found - leaving binary unsigned '
          '(TrollStore / sideload signers re-sign on install)', file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--input', help='input IPA')
    ap.add_argument('--output', help='output IPA')
    ap.add_argument('--binary', help='patch a standalone Mach-O instead of an IPA')
    ap.add_argument('--in-place', action='store_true')
    ap.add_argument('--entitlements', default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'entitlements.plist'))
    ap.add_argument('--no-sign', action='store_true')
    args = ap.parse_args()

    if args.binary:
        data = bytearray(open(args.binary, 'rb').read())
        print(f'[*] {args.binary}: {len(data)} bytes md5={hashlib.md5(data).hexdigest()}')
        apply_patches(data)
        out = args.binary if args.in_place else (args.output or args.binary + '.patched')
        open(out, 'wb').write(data)
        if not args.no_sign:
            sign_binary(out, args.entitlements)
        print(f'[ok] wrote {out}')
        return

    if not (args.input and args.output):
        die('need --input and --output (or --binary)')
    if os.path.abspath(args.input) == os.path.abspath(args.output):
        die('input and output must differ')

    zin = zipfile.ZipFile(args.input)
    names = zin.namelist()
    app_dirs = sorted({n.split('/')[1] for n in names
                       if n.startswith('Payload/') and n.count('/') >= 2})
    if len(app_dirs) != 1:
        die(f'expected exactly one .app inside Payload/, found {app_dirs}')
    app = f'Payload/{app_dirs[0]}'

    # locate the main executable through Info.plist
    import plistlib
    info = plistlib.loads(zin.read(f'{app}/Info.plist'))
    exe = info.get('CFBundleExecutable')
    if not exe:
        die('Info.plist has no CFBundleExecutable')
    exe_path = f'{app}/{exe}'
    print(f'[*] {args.input}')
    print(f'[*] bundle {info.get("CFBundleIdentifier")} {info.get("CFBundleShortVersionString")} '
          f'({info.get("CFBundleVersion")})  exe={exe_path}')

    data = bytearray(zin.read(exe_path))
    md5 = hashlib.md5(data).hexdigest()
    print(f'[*] main binary {len(data)} bytes md5={md5}')
    if md5 not in KNOWN_MD5:
        print('[*] warning: binary md5 is not a known build-60 payload; '
              'continuing with signature matching', file=sys.stderr)
    else:
        print(f'[*] matches {KNOWN_MD5[md5]}')

    applied = apply_patches(data, exe)
    assert len(applied) == len(PATCHES)

    tmpdir = tempfile.mkdtemp(prefix='minisfix-')
    tmp_exe = os.path.join(tmpdir, exe)
    open(tmp_exe, 'wb').write(data)
    if not args.no_sign:
        sign_binary(tmp_exe, args.entitlements)
    signed = open(tmp_exe, 'rb').read()

    out_tmp = args.output + '.tmp'
    with zipfile.ZipFile(out_tmp, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
        for zi in zin.infolist():
            if zi.filename == exe_path:
                payload, ctype = signed, zipfile.ZIP_STORED
            elif zi.is_dir():
                payload, ctype = b'', zipfile.ZIP_STORED
            else:
                payload, ctype = zin.read(zi.filename), zi.compress_type
            nzi = zipfile.ZipInfo(zi.filename, date_time=zi.date_time)
            nzi.compress_type = ctype
            nzi.external_attr = zi.external_attr
            nzi.internal_attr = zi.internal_attr
            nzi.create_system = zi.create_system
            nzi.create_version = zi.create_version
            nzi.extract_version = zi.extract_version
            nzi.flag_bits = zi.flag_bits & ~0x8
            zout.writestr(nzi, payload)
    zin.close()
    os.replace(out_tmp, args.output)

    with zipfile.ZipFile(args.output) as z:
        assert z.testzip() is None
        assert z.read(exe_path) == signed
        count = len(z.namelist())
    shutil.rmtree(tmpdir, ignore_errors=True)
    print(f'[ok] {args.output}  ({os.path.getsize(args.output)} bytes, {count} entries, '
          f'md5={hashlib.md5(open(args.output, "rb").read()).hexdigest()})')


if __name__ == '__main__':
    main()
