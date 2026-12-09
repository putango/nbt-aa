"""putango/nbt-aa: build nbt_decoder with the OPEN QNX 6.5.0 toolchain (GCC 4.4.2, mbalous/nbt-android-auto
toolchain/, no QNX SDP) and put it into the payload of the official valinet release built from the same base commit.

Why: valinet's CI needs a private archive (QNX SDP for Windows, HMI libraries, PEMs) that this fork does not have.
The only change on top of valinet's release commit is the reverse fix in src/android_auto/decoder/nbt_decoder.c
(Kammelleon/NBT-CarPlay 2abd0b7), so every other file of the payload stays byte-identical to that release.

How: build_qnx.py is used unchanged. It is pointed (NBT_QNX650) at a stand-in "SDP" whose qcc and ntox86-* are small
wrappers running i486-pc-nto-qnx6.5.0-gcc / -ar / ... in the toolchain container (docker exec CONTAINER, the repository
mounted at the same path). qcc's own options are translated: -V... dropped (C++ when it names _cpp), -lang-c++ -> g++,
-Wc,A,B -> A B.

  python3 scripts/build_open_decoder.py --container nbt-qnx --base-payload <release>/payload --version V

Output: installer/payload (as installer/make_payload.py writes it) and build/open-decoder/ (nbt_decoder, build.log,
compare.txt).
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_qnx  # noqa: E402
from build_all import Stage, add_repo_sources  # noqa: E402
from ffmpeg_qnx import add_ffmpeg  # noqa: E402

PREFIX = "i486-pc-nto-qnx6.5.0-"
OUT = ROOT / "build" / "open-decoder"
SDP = OUT / "sdp"

QCC = r'''#!/usr/bin/env python3
# qcc stand-in: the open GCC 4.4.2 in the toolchain container (scripts/build_open_decoder.py)
import os, sys
cxx, args = False, []
for a in sys.argv[1:]:
    if a.startswith("-V"):
        cxx = cxx or "_cpp" in a
    elif a == "-lang-c++":
        cxx = True
    elif a.startswith("-Wc,"):
        args += [x for x in a[4:].split(",") if x]
    else:
        args.append(a)
tool = "%s" + ("g++" if cxx else "gcc")
os.execvp("docker", ["docker", "exec", "-i", "-w", os.getcwd(), "%s", tool] + args)
'''

TOOL = r'''#!/bin/sh
exec docker exec -i -w "$PWD" %s %s%s "$@"
'''


def fake_sdp(container):
    """SDP/host/linux/x86/usr/bin with qcc and ntox86-{ar,strip,readelf,nm}: what build_qnx.tool() looks up."""
    bindir = build_qnx.host_dir(SDP) / "usr" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    (bindir / "qcc").write_text(QCC % (PREFIX, container))
    for name in ("ar", "strip", "readelf", "nm"):
        (bindir / ("ntox86-" + name)).write_text(TOOL % (container, PREFIX, name))
    for path in bindir.iterdir():
        path.chmod(0o755)
    (SDP / "license").mkdir(exist_ok=True)   # build_qnx only reports the folder
    os.environ[build_qnx.SDP_VARIABLE] = str(SDP)
    os.environ[build_qnx.CONFIGURATION_VARIABLE] = str(SDP)


def build_decoder(jobs):
    """FFmpeg + nbt_decoder exactly as build_qnx.compile_all() does (same commands), with the stand-in qcc."""
    work = OUT / "work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    stage = Stage(work)
    add_repo_sources(stage)
    add_ffmpeg(stage)
    build_qnx.use_toolchain()
    programs = OUT / "programs"
    programs.mkdir(exist_ok=True)
    with open(OUT / "build.log", "w", encoding="utf-8") as log:
        b = build_qnx.Build(work, programs, log, jobs or os.cpu_count() or 1)
        try:
            w, a = work, work / "src" / "android_auto"
            b.section("FFmpeg 2.8.22 (open GCC 4.4.2)")
            build_qnx.ffmpeg(b)
            b.section("nbt_decoder (open GCC 4.4.2)")
            # the command of build_qnx.compile_all()
            b.must(b.cc("-O2", "-Wall", "-Wextra", "-Wc,-std=gnu99",
                        "-I" + (w / "ffmpeg-lib/include").as_posix(), "-I" + (w / "ffmpeg").as_posix(),
                        (a / "decoder/nbt_decoder.c").as_posix(), (w / "ffmpeg-lib/libavcodec.a").as_posix(),
                        (w / "ffmpeg-lib/libavutil.a").as_posix(), "-lm", "-o", (programs / "nbt_decoder").as_posix()), w)
            b.say_times()
        finally:
            b.pool.shutdown()
    decoder = programs / "nbt_decoder"
    if not decoder.is_file() or decoder.stat().st_size == 0:
        raise SystemExit("nbt_decoder was not built (see %s)" % (OUT / "build.log"))
    return decoder


def built_from_release(base):
    """A build_all.py-like output folder (programs/, plugin-resources/) holding the base release's files."""
    slot = base / "slot"
    if not (slot / "cert.pem").is_file():
        raise SystemExit("%s: not a slots payload (no slot/cert.pem)" % base)
    built = OUT / "built"
    if built.exists():
        shutil.rmtree(built)
    programs, resources = built / "programs", built / "plugin-resources"
    programs.mkdir(parents=True)
    resources.mkdir()
    for f in slot.iterdir():
        if f.suffix in (".pem", ".sh"):
            continue                            # PEMs via --pem-dir, scripts from scripts/ (compared below)
        shutil.copy(f, (resources if f.name.startswith("NbtAndroidAuto") else programs) / f.name)
    shutil.copy(base / "plugin" / "libNbtAndroidAuto.so", programs / "libNbtAndroidAuto.so")
    shutil.copy(base / "plugin" / "NbtAndroidAuto.manifest", resources / "NbtAndroidAuto.manifest")
    icon = base / "rt" / "carplay.oem-icon.png"
    if icon.is_file():                          # make_payload.py takes it from local/
        (ROOT / "local").mkdir(exist_ok=True)
        shutil.copy(icon, ROOT / "local" / "carplay.oem-icon.png")
    return built


def compare(base, payload):
    """Every payload file against the base release: only nbt_decoder (and manifest.json) may differ."""
    old = {e["source"]: e for e in json.loads((base / "manifest.json").read_text())["files"]}
    new = {e["source"]: e for e in json.loads((payload / "manifest.json").read_text())["files"]}
    lines, bad = [], []
    for name in sorted(set(old) | set(new)):
        o, n = old.get(name), new.get(name)
        if not o or not n:
            state = "ONLY-NEW" if n else "ONLY-BASE"
        elif o["sha256"] == n["sha256"] and o["target"] == n["target"] and o["mode"] == n["mode"]:
            state = "SAME"
        else:
            state = "CHANGED"
        lines.append("%-10s %s" % (state, name))
        if state != "SAME" and name != "slot/nbt_decoder":
            bad.append(name)
    text = "\n".join(lines) + "\n"
    (OUT / "compare.txt").write_text(text)
    print(text)
    if bad:
        raise SystemExit("differs from the base release besides nbt_decoder: " + ", ".join(bad))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--container", required=True, help="running toolchain container (repository at the same path)")
    p.add_argument("--base-payload", type=Path, required=True, help="payload/ of the valinet release of the base commit")
    p.add_argument("--version", required=True, help="package version (shown in iDrive's Settings > About)")
    p.add_argument("-j", "--jobs", type=int)
    args = p.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    fake_sdp(args.container)
    decoder = build_decoder(args.jobs)
    base = args.base_payload.resolve()
    built = built_from_release(base)
    subprocess.run([sys.executable, str(ROOT / "installer/make_payload.py"), args.version, "--built", str(built),
                    "--pem-dir", str(base / "slot"), "--decoder", str(decoder)], check=True)
    compare(base, ROOT / "installer" / "payload")
    print("nbt_decoder sha256", hashlib.sha256(decoder.read_bytes()).hexdigest(), decoder.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
