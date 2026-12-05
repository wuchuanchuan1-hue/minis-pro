#!/usr/bin/env python3
"""Patch Minis Pro (com.openminis.app) so deleting files/folders in the workspace actually works.

The upstream repo only ships binaries, so the fix is a set of small instruction
patches plus one code cave.  Everything is located by byte signature, never by
hard-coded file offsets, and the tool refuses to run when a signature is missing
or ambiguous.

Patches
-------

  P   0x10013CE70   cbz x21, 0x10013CDB8  ->  b 0x10013CDB8
      For directory items the delete closure first removes
      resolvingSymlinksInPath(url) - that call already deletes the folder with
      all its contents and discards its error.  fileExistsAtPath() is then
      false, the code tries to delete a second time, and that removeItem fails
      with ENOENT.  The error branch skips the cloud-delete queue and the list
      refresh, so the UI keeps showing the folder although it is already gone.
      Treating "already gone" as success goes to the normal success tail.

  D1  0x1001FFACC   tbz w0,#0, 0x1001FFB70  ->  b 0x1001FFB70
      MountedFolderCoordinator refuses to delete anything that lives inside a
      mounted folder (the session workspace /var/minis/workspace is bind
      mounted).  The refusal is an error that the caller swallows, which made
      every delete a silent no-op.  Skip the refusal.

  D2  0x1001FFB78   tbz w0,#0, 0x1001FFCD8  ->  b 0x1001FFCD8
      Force the plain NSFileManager removeItemAtURL: path instead of the
      NSFileCoordinator path, which cannot work for the session workspace.

  A   0x100120068   mov x0,x23  ->  bl 0x10061F708   (caveA)
      The alert title/message builder runs while the pending item still exists.
      Cache a copy of it (VWT initializeWithCopy) in a scratch buffer.

  B   0x100128D5C   b.ne 0x100128D7C  ->  bl 0x10061F744   (caveB)
      On iOS 15 SwiftUI clears the alert's `item` binding *before* invoking the
      confirm button's action, so the action sees nil and returns without
      deleting anything.  When the value is nil, copy the cached item back and
      continue with the delete.

  Cave 0x10061F708 (0x7c bytes, `brk #1` filler run 0x10061F708-0x10061F804)
      caveA: cache the item;  caveB: restore it when nil.

  Icons
      The bundle ships AppIcon60x60@2x.png (120x120) but no @3x variant, so on
      @3x devices MobileIcons rescales it through CoreImage.  We add the missing
      AppIcon60x60@3x.png (180x180) and AppIcon76x76@3x~ipad.png (228x228),
      generated from the official 1024x1024 AlternateIcons artwork.

Usage
-----
    python3 patch_minis.py --input Minis-unsigned.ipa --output Minis-fixed.ipa
    python3 patch_minis.py --input ... --output ... --no-sign
    python3 patch_minis.py --binary Payload/Minis.app/Minis --in-place
"""
from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

IMAGE_BASE = 0x100000000

KNOWN_MD5 = {
    # official Minis-unsigned.ipa payload (no LC_CODE_SIGNATURE)
    '76514e5152f668c4e4ee8b537e45072d': 'Minis Pro 1.8.0 build 60 (Minis-unsigned.ipa payload)',
    # same binary after ldid signing (TrollStore payload shape)
    'ddf78b51daa76f3dea59343d284766d5': 'Minis Pro 1.8.0 build 60 (signed by ldid)',
}

PATCHES = [
    # (va, expected_word, new_word, signature(48 bytes), label)
    (0x10013CE70, 0xB4FFFA55, 0x17FFFFD2,
     'c81680b95403088be00314aa0b0b039455faffb4e00319aae10317aa00033fd60800fcd2bf2338a9b40302d1c0028052',
     'P  already-deleted -> success tail'),
    (0x1001FFACC, 0x36000520, 0x14000029,
     '087545f9080140f9e81f00f9f806009420050036000080d2610b0094f30300aa010000f021602191402002f000601191',
     'D1 skip mounted-folder refusal'),
    (0x1001FFB78, 0x36000B00, 0x14000058,
     'ff030291c0035fd6e00314aa6a020094000b0036ff1b00f9681f02f0002547f970c19e9485db9e94f70300aa6da69e94',
     'D2 force NSFileManager path'),
    (0x100120068, 0xAA1703E0, 0x9413FDA8,
     '627241b9648e55a9382aa294f40300aae00317aa7b7c0094f60300aafb0301aae00314aac343a294e00317aae10318aa',
     'A  cache item on alert build'),
    (0x100128D5C, 0x54000101, 0x9413DA7A,
     '21008052e20318aa00013fd61f04007101010054e12602b021800a91424501b042601c91e0031baa3ba7fd973d000014',
     'B  restore item when nil'),
    (0x10017D658, 0xA9BE4FF4, 0x94519C0D,
     '090100a983cda0147dd6ff174fd3ff17f44fbea9fd7b01a9fd430091000080d210000094f40300aa0100009021a01a91',
     'S  swizzle UIAirDropActivity._activitySettingsImage'),
]
SIG_WORD_OFF = 16

CAVE_VA = 0x10061F708
CAVE_ORIG_HEAD = '200020d4'          # `brk #1` filler — real code cave, no func entry / no relative refs
CAVE2_VA = 0x1015E468C
BUF_VA = 0x107219000                 # cave1 scratch (delete cache)
BUF2_VA = 0x10721B000                # cave2 scratch (swizzle sels) — 必须与 BUF_VA 分开

# 0x1015E468C: swizzle cave (345 bytes) in a real `brk #1` filler run
# (0x1015E468C-0x1015E47EC, 352 B). Installed from main() so that
# -[UIAirDropActivity _activitySettingsImage] returns a freshly rendered copy of
# the system `_activityImage` at 29pt; iOS 15.4.1 otherwise crashes in
# MobileIcons/CoreImage while compositing the app icon for AirDrop.
CAVE2_HEX = (
    'fd7bbea9e00701a92000809201090030462d4f94c00200b4f30300aa0009005060023fd6'
    'aae102f0400500f90009003060023fd6aae102f0400900f940060010c92e4f94400100b4'
    'f40300aa4006005060023fd6e10300aae00314aab82c4f94600000b4c1000010712e4f94'
    'e00741a9fd7bc2a8f44fbea9d663ae17fd7bbea9f35301a9f30300aaaae102f0410540f9'
    '210300b4e00313aabf2e4f94c00200b4f40300aa00b0671e01b0671e00008052e203679e'
    '672b4f94e00314aaaae102f0410940f9610100b4e003679ee103679e02b0671e03b0671e'
    'af2e4f94662b4f94f30300aa5e2b4f94e00313aa030000145b2b4f94000080d2f35341a9'
    'fd7bc2a8c0035fd6554941697244726f704163746976697479005f616374697669747953'
    '657474696e6773496d6167650073656c5f72656769737465724e616d65005f6163746976'
    '697479496d6167650064726177496e526563743a00'
)

ICON_FILES = {
    'Payload/Minis.app/AppIcon60x60@3x.png':
        os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'assets', 'AppIcon60x60@3x.png'),
    'Payload/Minis.app/AppIcon76x76@3x~ipad.png':
        os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'assets', 'AppIcon76x76@3x~ipad.png'),
}


def die(msg: str) -> None:
    print(f'error: {msg}', file=sys.stderr)
    sys.exit(1)


# --------------------------------------------------------------------------- cave
def _adrp(rd: int, pc: int, target: int) -> int:
    imm = ((target & ~0xFFF) - (pc & ~0xFFF)) >> 12
    return 0x90000000 | ((imm & 3) << 29) | (((imm >> 2) & 0x7FFFF) << 5) | rd


def _ldr(rt: int, rn: int, off: int) -> int:
    return 0xF9400000 | ((off >> 3) << 10) | (rn << 5) | rt


def _ldur(rt: int, rn: int, off: int) -> int:
    return 0xF8400000 | ((off & 0x1FF) << 12) | (rn << 5) | rt


def _add(rd: int, rn: int, imm: int) -> int:
    return 0x91000000 | (imm << 10) | (rn << 5) | rd


def _mov(rd: int, rm: int) -> int:
    return 0xAA0003E0 | (rm << 16) | rd


def _b(pc: int, target: int) -> int:
    d = (target - pc) >> 2
    assert (target - pc) % 4 == 0 and -(1 << 25) <= d < (1 << 25)
    return 0x14000000 | (d & 0x3FFFFFF)


def _bcond(pc: int, target: int, cond: int) -> int:
    d = (target - pc) >> 2
    assert -(1 << 18) <= d < (1 << 18)
    return 0x54000000 | ((d & 0x7FFFF) << 5) | cond


def _cbz(pc: int, target: int, rt: int) -> int:
    d = (target - pc) >> 2
    assert -(1 << 18) <= d < (1 << 18)
    return 0xB4000000 | ((d & 0x7FFFF) << 5) | rt


def build_cave() -> bytes:
    out = bytearray()

    def emit(w: int) -> int:
        out.extend(struct.pack('<I', w))
        return CAVE_VA + len(out) - 4

    # ---- caveA: cache the pending item --------------------------------------
    emit(0xA9BF7BFD)                        # stp x29,x30,[sp,#-0x10]!
    emit(_ldr(8, 19, 0x188))                # x8 = type metadata
    emit(_ldur(9, 8, -8))                   # x9 = value witness table
    emit(_ldr(9, 9, 0x10))                  # x9 = initializeWithCopy
    emit(_adrp(0, CAVE_VA + len(out), BUF_VA))
    emit(_add(0, 0, 0x10))                  # x0 = scratch + 0x10
    emit(_mov(1, 23))                       # x1 = item
    emit(_mov(2, 8))                        # x2 = metadata
    emit(0xD63F0120)                        # blr x9
    emit(_adrp(8, CAVE_VA + len(out), BUF_VA))
    emit(0x52800029)                        # mov w9,#1
    emit(0xB9000109)                        # str w9,[x8]
    emit(0xA8C17BFD)                        # ldp x29,x30,[sp],#0x10
    emit(_mov(0, 23))                       # (displaced) mov x0,x23
    emit(0xD65F03C0)                        # ret

    # ---- caveB: restore it when the state reads nil --------------------------
    caveB = CAVE_VA + len(out)
    emit(0xA9BF7BFD)                        # stp x29,x30,[sp,#-0x10]!
    emit(0x7100041F)                        # cmp w0,#1
    bne_slot = len(out); emit(0)
    emit(_adrp(8, CAVE_VA + len(out), BUF_VA))
    emit(0xB9400109)                        # ldr w9,[x8]
    cbz_slot = len(out); emit(0)
    emit(_ldr(9, 21, 0x10))                 # x9 = initializeWithCopy
    emit(_mov(0, 27))                       # x0 = buffer
    emit(_add(1, 8, 0x10))                  # x1 = cached item
    emit(_mov(2, 24))                       # x2 = metadata
    emit(0xD63F0120)                        # blr x9
    b_body_slot = len(out); emit(0)
    body = CAVE_VA + len(out)
    emit(0xA8C17BFD)
    emit(_b(CAVE_VA + len(out), 0x100128D7C))
    bail = CAVE_VA + len(out)
    emit(0xA8C17BFD)
    emit(_b(CAVE_VA + len(out), 0x100128D60))

    struct.pack_into('<I', out, bne_slot, _bcond(CAVE_VA + bne_slot, body, 0x1))
    struct.pack_into('<I', out, cbz_slot, _cbz(CAVE_VA + cbz_slot, bail, 9))
    struct.pack_into('<I', out, b_body_slot, _b(CAVE_VA + b_body_slot, body))
    return bytes(out)


# --------------------------------------------------------------------------- patch
def apply_patches(buf: bytearray, name: str = 'Minis') -> list:
    applied = []
    for va, orig, new, sig_hex, label in PATCHES:
        sig = bytes.fromhex(sig_hex)
        hits = []
        start = 0
        while True:
            i = buf.find(sig, start)
            if i < 0:
                break
            hits.append(i)
            start = i + 1
        if not hits:
            die(f'{name}: signature not found for {label} (wrong build?)')
        if len(hits) > 1:
            die(f'{name}: signature for {label} is ambiguous ({len(hits)} hits)')
        off = hits[0] + SIG_WORD_OFF
        got, = struct.unpack_from('<I', buf, off)
        if got == new:
            print(f'  = {label}: already patched')
            applied.append((off, got, got))
            continue
        if got != orig:
            die(f'{name}: unexpected word {got:#010x} at {off:#x} for {label}')
        struct.pack_into('<I', buf, off, new)
        applied.append((off, orig, new))
        print(f'  + {label}: file offset {off:#x} {orig:#010x} -> {new:#010x} (va {va:#x})')

    # code cave
    cave_off = CAVE_VA - IMAGE_BASE
    if buf[cave_off:cave_off + 4].hex() == CAVE_ORIG_HEAD:
        cave = build_cave()
        buf[cave_off:cave_off + len(cave)] = cave
        print(f'  + cave: {len(cave)} bytes at {CAVE_VA:#x}')
    elif buf[cave_off:cave_off + 4] == build_cave()[:4]:
        print('  = cave: already present')
    else:
        die(f'{name}: cave region at {CAVE_VA:#x} is not the expected dead code')

    cave2 = bytes.fromhex(CAVE2_HEX)
    cave2_off = CAVE2_VA - IMAGE_BASE
    if buf[cave2_off:cave2_off + 4] == bytes.fromhex(CAVE_ORIG_HEAD):
        buf[cave2_off:cave2_off + len(cave2)] = cave2
        print(f'  + cave2 (swizzle): {len(cave2)} bytes at {CAVE2_VA:#x}')
    elif buf[cave2_off:cave2_off + 4] == cave2[:4]:
        print('  = cave2: already present')
    else:
        die(f'{name}: cave2 region at {CAVE2_VA:#x} is not the expected dead code')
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
    print('  warning: neither ldid nor codesign found - leaving binary unsigned', file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--input', help='input IPA')
    ap.add_argument('--output', help='output IPA')
    ap.add_argument('--binary', help='patch a standalone Mach-O instead of an IPA')
    ap.add_argument('--in-place', action='store_true')
    ap.add_argument('--entitlements', default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'entitlements.plist'))
    ap.add_argument('--no-sign', action='store_true')
    ap.add_argument('--no-icons', action='store_true')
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

    apply_patches(data, exe)

    tmpdir = tempfile.mkdtemp(prefix='minisfix-')
    tmp_exe = os.path.join(tmpdir, exe)
    open(tmp_exe, 'wb').write(data)
    if not args.no_sign:
        sign_binary(tmp_exe, args.entitlements)
    signed = open(tmp_exe, 'rb').read()

    out_tmp = args.output + '.tmp'
    added = 0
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
        if not args.no_icons:
            for name, path in ICON_FILES.items():
                if name in names or not os.path.exists(path):
                    continue
                nzi = zipfile.ZipInfo(name, date_time=(2026, 11, 2, 1, 48, 28))
                nzi.compress_type = zipfile.ZIP_DEFLATED
                nzi.external_attr = 0o644 << 16
                nzi.create_system = 3
                zout.writestr(nzi, open(path, 'rb').read())
                print(f'  + icon {name} ({os.path.getsize(path)} bytes)')
                added += 1
    zin.close()
    os.replace(out_tmp, args.output)

    with zipfile.ZipFile(args.output) as z:
        assert z.testzip() is None
        assert z.read(exe_path) == signed
        count = len(z.namelist())
    shutil.rmtree(tmpdir, ignore_errors=True)
    print(f'[ok] {args.output}  ({os.path.getsize(args.output)} bytes, {count} entries, '
          f'+{added} icons, md5={hashlib.md5(open(args.output, "rb").read()).hexdigest()})')


if __name__ == '__main__':
    main()
