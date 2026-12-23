#!/usr/bin/env python3
"""ProtoBox's pinned Arduino libraries (ADR 0031).

  python3 libraries.py lock INDEX.json.gz [--cache DIR]
      Resolves every line of libraries.txt in the Arduino library index, downloads each zip, checks its SHA-256,
      lists its headers and writes libraries.lock.json. Fails if a library depends on one that is not pinned.
  python3 libraries.py install DEST
      (In the image build.) Downloads every library in libraries.lock.json, checks its SHA-256 and unpacks it to
      DEST/<name>@<version>/ with the library's own folder at the top.
  python3 libraries.py selftest DEST
      (In the image.) Compiles a sketch including each library's headers for a board it supports.
  python3 libraries.py sql
      Prints the registry rows (public.firmware_libraries) for a migration.

Only the standard library is used. Nothing from a zip is ever run: zips are listed and unpacked, never executed.
"""
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PINS = os.path.join(HERE, "libraries.txt")
LOCK = os.path.join(HERE, "libraries.lock.json")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.+-]{0,62}$")
VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+){0,3}([-+][A-Za-z0-9.]+)?$")
HEADER_RE = re.compile(r"^[A-Za-z0-9_+.-]+\.(h|hpp)$")
URL_RE = re.compile(r"^https://downloads\.arduino\.cc/libraries/[A-Za-z0-9_./+-]+\.zip$")
# Board each library architecture is checked on in the self-test, in order of preference.
TEST_BOARDS = [("avr", "arduino:avr:uno"), ("esp32", "esp32:esp32:esp32"), ("rp2040", "rp2040:rp2040:rpipico")]


def read_pins(path=PINS):
    pins = []
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, version = line.rpartition("@")
        if not sep or not NAME_RE.match(name) or not VERSION_RE.match(version):
            raise SystemExit(f"libraries.txt line {n}: expected name@version, got {line!r}")
        if (name, version) in pins:
            raise SystemExit(f"libraries.txt line {n}: {line} twice")
        pins.append((name, version))
    return pins


def major(version):
    return int(version.split(".")[0].split("-")[0].split("+")[0])


def version_key(version):
    return [int(x) if x.isdigit() else -1 for x in re.split(r"[.+-]", version)]


def headers_in(zip_path):
    """Top-level headers of the library: in src/ (1.5 format) or the library's root folder (old format)."""
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
    found = set()
    for n in names:
        parts = n.split("/")
        if len(parts) == 3 and parts[1] == "src" and HEADER_RE.match(parts[2]):
            found.add(parts[2])
        elif len(parts) == 2 and HEADER_RE.match(parts[1]):
            found.add(parts[1])
    return sorted(found)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, checksum):
    if not URL_RE.match(url):
        raise SystemExit(f"refusing to download {url}: not an Arduino library download")
    if not os.path.exists(dest) or sha256_of(dest) != checksum:
        with urllib.request.urlopen(url, timeout=60) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    got = sha256_of(dest)
    if got != checksum:
        raise SystemExit(f"{url}: SHA-256 {got} does not match the index ({checksum})")


def resolve(pins, index):
    """Index entries for the pins, with every dependency checked against the pins."""
    by = {(e["name"], e["version"]): e for e in index}
    names = {n for n, _ in pins}
    out = []
    for name, version in pins:
        e = by.get((name, version))
        if e is None:
            raise SystemExit(f"{name}@{version} is not in the Arduino library index")
        deps = sorted({d["name"] for d in e.get("dependencies", [])})
        missing = [d for d in deps if d not in names]
        if missing:
            raise SystemExit(f"{name}@{version} needs {', '.join(missing)}: pin them in libraries.txt")
        checksum = e["checksum"]
        if not checksum.startswith("SHA-256:"):
            raise SystemExit(f"{name}@{version}: no SHA-256 in the index")
        archs = sorted(a for a in e.get("architectures", []) if a) or ["*"]
        out.append({
            "name": name,
            "version": version,
            "url": e["url"],
            "sha256": checksum[len("SHA-256:"):].lower(),
            "size": e.get("size"),
            "depends": deps,
            "architectures": archs,
            "author": (e.get("author") or "").split("<")[0].strip()[:120],
            "sentence": (e.get("sentence") or "")[:300],
            "website": e.get("website") or "",
        })
    return out


def cmd_lock(index_path, cache):
    index = json.load(gzip.open(index_path))["libraries"]
    entries = resolve(read_pins(), index)
    os.makedirs(cache, exist_ok=True)
    for e in entries:
        z = os.path.join(cache, f"{e['name']}@{e['version']}.zip".replace(" ", "_"))
        download(e["url"], z, e["sha256"])
        e["includes"] = headers_in(z)
        if not e["includes"]:
            raise SystemExit(f"{e['name']}@{e['version']}: no headers found")
    with open(LOCK, "w", encoding="utf-8") as f:
        json.dump({"libraries": entries}, f, indent=1, sort_keys=True)
        f.write("\n")
    print(f"wrote {len(entries)} libraries to libraries.lock.json")


def load_lock():
    return json.load(open(LOCK, encoding="utf-8"))["libraries"]


def lib_dir(dest, name, version):
    if not NAME_RE.match(name) or not VERSION_RE.match(version):
        raise ValueError("bad library")
    return os.path.join(dest, f"{name}@{version}")


def safe_extract(zip_path, target):
    """Unpacks the zip's single top folder into target, refusing absolute paths, '..' and links."""
    with zipfile.ZipFile(zip_path) as z:
        tops = {n.split("/")[0] for n in z.namelist()}
        if len(tops) != 1:
            raise SystemExit(f"{zip_path}: expected one top folder, found {len(tops)}")
        tmp = tempfile.mkdtemp(dir=os.path.dirname(target))
        for info in z.infolist():
            n = info.filename
            if n.startswith("/") or ".." in n.split("/") or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise SystemExit(f"{zip_path}: unsafe entry {n!r}")
        z.extractall(tmp)
        os.rename(os.path.join(tmp, tops.pop()), target)
        os.rmdir(tmp)


def cmd_install(dest):
    os.makedirs(dest, exist_ok=True)
    work = tempfile.mkdtemp()
    for e in load_lock():
        z = os.path.join(work, "lib.zip")
        download(e["url"], z, e["sha256"])
        target = lib_dir(dest, e["name"], e["version"])
        if os.path.exists(target):
            shutil.rmtree(target)
        safe_extract(z, target)
        os.remove(z)
        print(f"installed {e['name']}@{e['version']}")
    shutil.rmtree(work)


def test_board(archs):
    for arch, fqbn in TEST_BOARDS:
        if "*" in archs or arch in archs:
            return fqbn
    return None


def main_headers(dest, e):
    """The headers a sketch includes to use the library: its library.properties `includes=` when it names them, else
    the header named after the library (Adafruit_NeoPixel.h for "Adafruit NeoPixel"), else its .h headers. Chip-only
    and internal headers (rp2040_pio.h, ir_Template.hpp) are not meant to be included alone."""
    props = os.path.join(lib_dir(dest, e["name"], e["version"]), "library.properties")
    if os.path.exists(props):
        for line in open(props, encoding="utf-8", errors="replace"):
            if line.startswith("includes="):
                # Only headers the library really has: ESP32Servo 3.2.1 still names analogWrite.h, long gone.
                named = [h.strip() for h in line[len("includes="):].split(",") if h.strip() in e["includes"]]
                if named:
                    return named
    squash = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    want = {squash(e["name"]), squash(e["name"]).replace("library", "").replace("arduino", "")}
    own = [h for h in e["includes"] if squash(h.rsplit(".", 1)[0]) in want]
    return own or [h for h in e["includes"] if h.endswith(".h")] or e["includes"]


def cmd_selftest(dest):
    """Each pinned library compiles from its main headers, on a board it supports, with the rest of the pinned set
    available (as a project that locked them all: the worker passes a project's whole lock). Some libraries need one
    they do not declare (DallasTemperature 4.1.0 includes OneWire.h with no depends= line)."""
    libs = {(e["name"], e["version"]): e for e in load_lock()}
    latest = {}
    for (name, version), e in libs.items():
        latest.setdefault(name, {})[version] = e
    newest = {n: max(vs, key=version_key) for n, vs in latest.items()}
    failed = []
    for (name, version), e in sorted(libs.items()):
        fqbn = test_board(e["architectures"])
        if fqbn is None:
            print(f"skip {name}@{version}: no ProtoBox board among {e['architectures']}")
            continue
        sketch = tempfile.mkdtemp()
        os.makedirs(os.path.join(sketch, "s"))
        with open(os.path.join(sketch, "s", "s.ino"), "w") as f:
            f.write("".join(f"#include <{h}>\n" for h in main_headers(dest, e)) + "void setup(){}\nvoid loop(){}\n")
        args = ["arduino-cli", "compile", "--fqbn", fqbn, "--build-path", os.path.join(sketch, "b")]
        for d in sorted(newest):
            args += ["--library", lib_dir(dest, d, version if d == name else newest[d])]
        r = subprocess.run(args + [os.path.join(sketch, "s")], capture_output=True, text=True, timeout=600)
        shutil.rmtree(sketch)
        print(("ok  " if r.returncode == 0 else "FAIL") + f" {name}@{version} on {fqbn}")
        if r.returncode != 0:
            failed.append(f"{name}@{version}")
            print(r.stderr[-2000:])
    if failed:
        raise SystemExit("libraries that do not compile: " + ", ".join(failed))


def q(s):
    return "'" + str(s).replace("'", "''") + "'"


def arr(xs):
    return "array[" + ", ".join(q(x) for x in xs) + "]::text[]" if xs else "'{}'::text[]"


def seed_sql(entries):
    rows = []
    for e in entries:
        rows.append(
            f"  ({q(e['name'])}, {q(e['version'])}, {arr(e['includes'])}, {arr(e['depends'])}, "
            f"{arr(e['architectures'])}, {q(e['author'])}, {q(e['sentence'])}, {q(e['website'])})"
        )
    return (
        "insert into public.firmware_libraries\n"
        "  (name, version, includes, depends, architectures, author, sentence, website) values\n"
        + ",\n".join(rows)
        + "\non conflict (name, version) do nothing;\n"
    )


def main(argv):
    if len(argv) >= 2 and argv[0] == "lock":
        cache = argv[argv.index("--cache") + 1] if "--cache" in argv else os.path.join(tempfile.gettempdir(), "pb-libs")
        return cmd_lock(argv[1], cache)
    if len(argv) == 2 and argv[0] == "install":
        return cmd_install(argv[1])
    if len(argv) == 2 and argv[0] == "selftest":
        return cmd_selftest(argv[1])
    if argv == ["sql"]:
        return sys.stdout.write(seed_sql(load_lock()))
    raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
