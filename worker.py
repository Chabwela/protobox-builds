#!/usr/bin/env python3
"""ProtoBox firmware build worker (ADR 0029, hosts per ADR 0030).

Polls the build queue in Supabase (public.firmware_worker_claim), compiles each sketch with arduino-cli inside a fresh
container that has no network, and reports the result (public.firmware_worker_finish). It only ever calls out: no
open ports. The same program is the cloud engine (one GitHub Actions run, with --until-idle), a ProtoBox-run server,
and a student's own computer (a paired agent that takes only its owner's builds).

Settings come from the environment (see protobox-compile-worker.env.example):
  SUPABASE_URL, SUPABASE_ANON_KEY   the public project URL and anon key (the same ones the apps use)
  WORKER_KEY                        this machine's own key; Supabase keeps only its sha256 (RUNBOOK)
  SANDBOX_IMAGE                     the compile image built from Dockerfile (default protobox-compile)
  COMPILE_TIMEOUT                   seconds before a build is stopped (default 60; ESP32 and Pico get at least 120, ADR 0034)
  ESP32_TEST_RUN                    1 to boot each ESP32 build in QEMU and keep its serial output and output pins (default off, ADR 0034, 0035)
  ESP32_TEST_SECONDS                how long that test run lasts (default 5, at most 20)
  SANDBOX_BOARDS                    FQBN prefixes the image can build, comma-separated (e.g. arduino:avr:); unset = all.
                                    A claimed build for another board is kept in HOLD_FILE and the worker exits, so the
                                    cloud run can load the full image and go on with --resume (ADR 0095)
  HOLD_FILE                         where that build is kept (default /tmp/protobox-held-build.json)
  MIN_RUN_SECONDS                   with --until-idle, never stop for idleness before this (default 0). The database
                                    starts no new cloud run within 4 minutes of the last; a run that ended sooner would
                                    leave a build queued in that gap with nothing to take it (ADR 0095)

Options:
  --until-idle SECONDS   exit after SECONDS without work (and after MAX_RUN_SECONDS in all, default 900): a cloud run
  --resume               first build the one kept in HOLD_FILE by a worker whose image could not (ADR 0095)
  --selftest BOARD       compile Blink for BOARD and print the time, without the queue (no keys needed): measures a
                         cloud run end to end, including the hand-on to the full image (RUNBOOK)

Student code is compiled here. It is never run on this machine: the only time it executes is the optional ESP32
test run, inside Espressif's QEMU emulator, in a second container with no network, a read-only program and a time
limit (ADR 0034). Its output pins are read from QEMU's write trace (ADR 0035). Standard library only.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

# Fallback when the queue does not say (older database): board code -> FQBN, the file to send back, and its kind.
# The board registry (public.board_targets) is the source; claim returns fqbn and artifact_kind from it.
BOARDS = {
    "uno": ("arduino:avr:uno", "sketch.ino.hex", "hex"),
    "nano": ("arduino:avr:nano:cpu=atmega328", "sketch.ino.hex", "hex"),
    "mega": ("arduino:avr:mega:cpu=atmega2560", "sketch.ino.hex", "hex"),
    "esp32": ("esp32:esp32:esp32", "sketch.ino.bin", "bin"),
    "pico": ("rp2040:rp2040:rpipico", "sketch.ino.uf2", "uf2"),
}
ARTIFACT_FILE = {"hex": "sketch.ino.hex", "bin": "sketch.ino.bin", "uf2": "sketch.ino.uf2"}

MAX_ARTIFACT = 4 * 1024 * 1024
# Their cores compile far more than an AVR's: a real ESP32 Blink took 55-58 s and a Pico Blink 40 s in the image
# (2026-12-22), too close to 60 s. They get at least this long (ADR 0034); the AVR boards keep COMPILE_TIMEOUT.
HEAVY_BOARD_TIMEOUT = {"esp32": 120, "pico": 120}
MAX_LOG = 32000
DIAG = re.compile(r"^(?P<file>[^\s:][^:\n]*):(?P<line>\d+):(?:(?P<col>\d+):)? (?P<sev>fatal error|error|warning|note): (?P<msg>.+)$")
SIZE_PROGRAM = re.compile(r"Sketch uses (\d+) bytes")
SIZE_RAM = re.compile(r"Global variables use (\d+) bytes")
PATHS = re.compile(r"(/work/sketch/|/tmp/build/[^\s:]*/|/home/builder/\.arduino15/[^\s:]*/)")


def clean_log(text):
    """The compiler's output without the container's paths, trimmed to what the database keeps."""
    text = PATHS.sub("", text)
    return text if len(text) <= MAX_LOG else text[: MAX_LOG - 40] + "\n… (output shortened)"


def parse_diagnostics(text):
    """Compiler messages about the student's sketch: [{file, line, column, severity, message}] (at most 50)."""
    out = []
    for raw in text.splitlines():
        m = DIAG.match(PATHS.sub("", raw.strip()))
        if not m:
            continue
        sev = "error" if m.group("sev") in ("error", "fatal error") else m.group("sev")
        out.append({
            "file": os.path.basename(m.group("file")),
            "line": int(m.group("line")),
            "column": int(m.group("col")) if m.group("col") else None,
            "severity": sev,
            "message": m.group("msg").strip()[:500],
        })
        if len(out) >= 50:
            break
    return out


def parse_sizes(text):
    p, r = SIZE_PROGRAM.search(text), SIZE_RAM.search(text)
    return (int(p.group(1)) if p else None, int(r.group(1)) if r else None)


# Pinned libraries inside the image, one folder per version (libraries.py install, ADR 0031).
LIB_ROOT = "/home/builder/protobox-libs"
LIB_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.+-]{0,62}")
LIB_VERSION_RE = re.compile(r"[0-9]+(\.[0-9]+){0,3}([-+][A-Za-z0-9.]+)?")
MAX_LIBRARIES = 40


def library_args(libraries):
    """--library for each locked version, or None if the lock is not something this worker should pass on."""
    libraries = libraries or []
    if not isinstance(libraries, list) or len(libraries) > MAX_LIBRARIES:
        return None
    args = []
    for lib in libraries:
        name, version = (lib or {}).get("name"), (lib or {}).get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            return None
        if not LIB_NAME_RE.fullmatch(name) or not LIB_VERSION_RE.fullmatch(version):
            return None
        args += ["--library", f"{LIB_ROOT}/{name}@{version}"]
    return args


def sandbox_command(image, job_name, sketch_dir, out_dir, fqbn, libraries=()):
    """docker run for one build: no network, read-only system, limited memory, CPU and processes, no privileges."""
    return [
        "docker", "run", "--rm", "--name", job_name,
        "--network", "none",
        "--memory", "1536m", "--memory-swap", "1536m", "--cpus", "1.5", "--pids-limit", "256",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,exec,size=768m",
        "-v", f"{sketch_dir}:/work/sketch:ro",
        "-v", f"{out_dir}:/work/out:rw",
        image,
        "arduino-cli", "compile", "--fqbn", fqbn, *libraries,
        "--build-path", "/tmp/build", "--output-dir", "/work/out", "/work/sketch",
    ]


# ESP32 test run (ADR 0034): the merged flash image the ESP32 core writes next to the program.
ESP32_IMAGE = "sketch.ino.merged.bin"
# The program with its symbols: gdb finds the core's __pinMode in it (esp32_inputs.py).
ESP32_ELF = "sketch.ino.elf"
QEMU = "/opt/qemu-esp/bin/qemu-system-xtensa"
MAX_TEST_LOG = 8000
TEST_RUN_HEADER = ("\n--- Test run on an emulated ESP32 (QEMU), {s} seconds. Serial output and output pins, with "
                   "the inputs your test-run lines set. ---\n")
PINS_MARKER = "\n--- Output pins ---\n"
# Between the program's serial output and the pin writes in the container's output.
GPIO_SPLIT = "@@protobox-gpio@@"
# Espressif QEMU keeps no pin state (GPIO_OUT reads 0), but its memory_region_ops_write trace records every write the
# program makes to esp32.gpio (proven 2026-12-22, gap analysis section 6). Only the output registers are kept:
# OUT, OUT_W1TS, OUT_W1TC (GPIO0-31) and OUT1, OUT1_W1TS, OUT1_W1TC (GPIO32-39).
GPIO_REGS = {0x3FF44004: ("set", 0), 0x3FF44008: ("on", 0), 0x3FF4400C: ("off", 0),
             0x3FF44010: ("set", 32), 0x3FF44014: ("on", 32), 0x3FF44018: ("off", 32)}
# GPIO6-11 drive the flash chip; they are never the student's pins.
FLASH_PINS = set(range(6, 12))
MAX_GPIO_LINES = 4000
GDB = "/home/builder/.arduino15/packages/esp32/tools/xtensa-esp-elf-gdb/12.1_20231023/bin/xtensa-esp32-elf-gdb"
INPUTS_SCRIPT = "/opt/protobox/esp32_inputs.py"
# Runs inside the test-run container. Nothing in it comes from the student: {s} is an integer from the env, and the
# inputs reach esp32_inputs.py as PB_INPUTS, built by test_run_inputs() from validated numbers only.
# QEMU starts paused (-S) with its gdb stub (-s); gdb attaches, loads esp32_inputs.py and lets it run. Both are killed
# at the time limit.
TEST_RUN_SCRIPT = (
    "mkfifo /tmp/trace; "
    # awk keeps reading after its limit, so QEMU never blocks or dies on a full pipe.
    "awk '/esp32[.]gpio/ && /addr 0x3ff440(04|08|0c|10|14|18) / {{ if (n++ < " + str(MAX_GPIO_LINES) + ") print }}' "
    "/tmp/trace > /tmp/gpio & "
    # Without test-run inputs QEMU runs freely; with them it waits (-S) for gdb, which only costs time when needed.
    # An image older than ADR 0036 has no inputs script; then QEMU runs freely and the log says inputs were not set.
    'g=""; n=""; if [ -n "$PB_INPUTS$PB_PULLS$PB_PARTS" ]; then if [ -f ' + INPUTS_SCRIPT + ' ]; then g="-s -S"; else n=" noinputs"; fi; fi; '
    "date +%s.%N > /tmp/start; "
    "timeout -s KILL {s} " + QEMU + " -nographic -machine esp32 -msg timestamp=on $g "
    "-trace memory_region_ops_write -D /tmp/trace "
    "-drive file=/work/out/" + ESP32_IMAGE + ",if=mtd,format=raw,snapshot=on < /dev/null & "
    "q=$!; "
    'if [ -n "$g" ]; then sleep 0.3; '
    "timeout -s KILL {s} " + GDB + " --batch /work/out/" + ESP32_ELF + " -ex 'target remote :1234' -ex 'source " + INPUTS_SCRIPT + "' "
    "-ex continue > /tmp/gdb.log 2>&1 & fi; "
    "wait $q; echo $?$n > /tmp/rc; wait; echo; echo " + GPIO_SPLIT + "; cat /tmp/rc /tmp/start /tmp/gpio; "
    "cat /tmp/pulls /tmp/parts 2>/dev/null; true"
)

# "// test-run: GPIO4 LOW at 1s, HIGH at 2s" or "// test-run: GPIO34 1.2V, 3.3V at 2s" in the student's sketch.
TEST_LINE = re.compile(r"^\s*//\s*test-run\s*:\s*(.*)$", re.IGNORECASE)
TEST_PIN = re.compile(r"^GPIO\s*(\d{1,2})\s+(.+)$", re.IGNORECASE)
TEST_STEP = re.compile(r"^(HIGH|LOW|(\d+(?:\.\d+)?)\s*V)(?:\s+at\s+(\d+(?:\.\d+)?)\s*s)?$", re.IGNORECASE)
# ESP32 GPIOs that exist and are not wired to the flash chip; and those with an ADC channel (ADC1, then ADC2).
INPUT_PINS = set(range(40)) - {6, 7, 8, 9, 10, 11, 20, 24, 28, 29, 30, 31}
ADC_PINS = {32, 33, 34, 35, 36, 37, 38, 39, 0, 2, 4, 12, 13, 14, 15, 25, 26, 27}
MAX_INPUT_PINS = 8
# esp32_inputs.py's rule, told to the student. Pull-ups come from the program's own pinMode() calls.
PIN_RULE = ("Before its first step a pin reads the opposite level. A pin you do not set reads HIGH if your program "
            "set it to INPUT_PULLUP, and LOW otherwise (on a real board a pin with nothing wired and no pull can read "
            "either). The emulator takes a few seconds to start, so a step late in the run may not be reached.")
# The program uses a pull-up or pull-down: gdb attaches to follow its pinMode() calls even with no test-run lines.
PULL_USE = re.compile(r"\bINPUT_PULL(?:UP|DOWN)\b")
_PULL_LINE = re.compile(r"^pull (\d{1,2}) ([01])$", re.MULTILINE)
MAX_INPUT_STEPS = 20
# Parts a test-run line can add (ADR 0041), answered by esp32_parts.py: "// test-run: MPU6050 tilt 30",
# "// test-run: LCD1602 at 0x3F", "// test-run: OLED", "// test-run: HC-SR04 echo GPIO18 50cm".
PART_WORD = re.compile(r"^(MPU-?6050|LCD\s*1602|SSD1306|OLED|HC-?SR04)\b", re.IGNORECASE)
PART_AT = r"(?:\s+at\s+0x([0-9a-f]{2}))?"
PART_LINES = {
    "mpu": re.compile(r"^MPU-?6050" + PART_AT + r"(?:\s+tilt\s+(-?\d+(?:\.\d+)?)\s*(?:°|deg(?:rees)?)?)?$", re.I),
    "lcd": re.compile(r"^LCD\s*1602" + PART_AT + "$", re.I),
    "oled": re.compile(r"^(?:SSD1306|OLED)" + PART_AT + "$", re.I),
    "hcsr04": re.compile(r"^HC-?SR04\s+echo\s+GPIO\s*(\d{1,2})\s+(\d+(?:\.\d+)?)\s*cm$", re.I),
}
# The addresses each module can be set to (datasheets: MPU-6050 AD0; PCF8574/PCF8574A backpacks; SSD1306 SA0).
PART_ADDRESSES = {"mpu": (0x68, 0x69), "lcd": (0x27, 0x3F), "oled": (0x3C, 0x3D)}
PART_NAMES = {"mpu": "MPU-6050", "lcd": "16x2 LCD (LCD1602, PCF8574 backpack)", "oled": "SSD1306 128x64 OLED"}
PART_EXAMPLES = {"mpu": "MPU6050 tilt 30", "lcd": "LCD1602 at 0x27", "oled": "OLED at 0x3C",
                 "hcsr04": "HC-SR04 echo GPIO18 50cm"}
_PART_REPORT = re.compile(r"^part (.+)$", re.MULTILINE)


def test_run_parts(source):
    """(PB_PARTS, what was added in words, problems) from "// test-run:" lines that name a part. Only validated
    numbers go into PB_PARTS."""
    parts, words, problems, used, sonar = [], [], [], set(), False
    for n, line in enumerate((source or "").splitlines(), 1):
        m = TEST_LINE.match(line)
        text = m.group(1).strip() if m else ""
        if not m or not PART_WORD.match(text):
            continue
        kind = next((k for k, rx in PART_LINES.items() if rx.match(text)), None)
        if kind is None:
            word = PART_WORD.match(text).group(1).lower().replace("-", "").replace(" ", "")
            kind = {"mpu6050": "mpu", "lcd1602": "lcd", "ssd1306": "oled", "oled": "oled"}.get(word, "hcsr04")
            problems.append(f"Line {n}: write it as // test-run: {PART_EXAMPLES[kind]}")
            continue
        g = PART_LINES[kind].match(text).groups()
        if kind == "hcsr04":
            pin, cm = int(g[0]), float(g[1])
            if sonar:
                problems.append(f"Line {n}: only one HC-SR04 can be added; this line is ignored.")
            elif pin not in INPUT_PINS:
                problems.append(f"Line {n}: GPIO{pin} cannot be used as an input on the ESP32.")
            elif not 2 <= cm <= 400:
                problems.append(f"Line {n}: the HC-SR04 measures 2 to 400 cm.")
            else:
                sonar = True
                parts.append(f"hcsr04:{pin}:{cm:g}")
                words.append(f"HC-SR04: echo on GPIO{pin}, obstacle at {cm:g} cm")
            continue
        addr = int(g[0], 16) if g[0] else PART_ADDRESSES[kind][0]
        if addr not in PART_ADDRESSES[kind]:
            problems.append(f"Line {n}: the {PART_NAMES[kind]} can only be at "
                            + " or ".join(f"0x{a:02X}" for a in PART_ADDRESSES[kind]) + ".")
            continue
        if addr in used:
            problems.append(f"Line {n}: another part is already at 0x{addr:02X}; this line is ignored.")
            continue
        used.add(addr)
        if kind == "mpu":
            tilt = float(g[1] or 0)
            if not -180 <= tilt <= 180:
                problems.append(f"Line {n}: write a tilt from -180 to 180 degrees.")
                used.discard(addr)
                continue
            parts.append(f"mpu:{addr:02x}:{tilt:g}")
            words.append(f"{PART_NAMES[kind]} at 0x{addr:02X}, tilted {tilt:g}° about X, still")
        else:
            parts.append(f"{kind}:{addr:02x}")
            words.append(f"{PART_NAMES[kind]} at 0x{addr:02X}")
    return ";".join(parts), words, problems


def test_run_inputs(source, seconds):
    """(PB_INPUTS, what was set in words, problems) from the sketch's "// test-run:" lines. Only validated numbers go
    into PB_INPUTS. The source itself is never logged."""
    pins, problems = {}, []
    for n, line in enumerate((source or "").splitlines(), 1):
        m = TEST_LINE.match(line)
        if not m:
            continue
        if PART_WORD.match(m.group(1).strip()):
            continue  # a part: test_run_parts() reads it
        pm = TEST_PIN.match(m.group(1).strip())
        if not pm:
            problems.append(f"Line {n}: start with the pin, for example GPIO4 LOW at 1s.")
            continue
        pin = int(pm.group(1))
        if pin not in INPUT_PINS:
            problems.append(f"Line {n}: GPIO{pin} cannot be used as an input on the ESP32.")
            continue
        steps, ok = [], True
        for part in pm.group(2).split(","):
            sm = TEST_STEP.match(part.strip())
            if not sm:
                problems.append(f"Line {n}: write HIGH, LOW or a voltage such as 1.5V, then optionally 'at 2s'.")
                ok = False
                break
            at = float(sm.group(3) or 0)
            if at > seconds:
                problems.append(f"Line {n}: {at:g} s is after the test run ends ({seconds} s).")
                ok = False
                break
            if sm.group(2) is not None:
                volts = float(sm.group(2))
                if pin not in ADC_PINS:
                    problems.append(f"Line {n}: GPIO{pin} cannot read a voltage; the ESP32's ADC pins are "
                                    "GPIO32-39, 0, 2, 4, 12-15 and 25-27.")
                    ok = False
                    break
                if volts > 3.3:
                    problems.append(f"Line {n}: {volts:g} V is above the ESP32's 3.3 V.")
                    ok = False
                    break
                steps.append((at, "a", round(volts / 3.3 * 4095), f"{volts:g} V"))
            else:
                high = sm.group(1).upper() == "HIGH"
                steps.append((at, "d", int(high), "HIGH" if high else "LOW"))
        if not ok:
            continue
        if pin in pins:
            problems.append(f"Line {n}: GPIO{pin} is already set on an earlier line; this line is ignored.")
            continue
        if len(pins) == MAX_INPUT_PINS:
            problems.append(f"Line {n}: at most {MAX_INPUT_PINS} pins can be set; this line is ignored.")
            continue
        pins[pin] = sorted(steps)[:MAX_INPUT_STEPS]
    parts, words = [], []
    for pin, steps in sorted(pins.items()):
        kind = "a" if any(k == "a" for _, k, _, _ in steps) else "d"
        values = [(v if k == kind else (4095 if v else 0) if kind == "a" else int(v >= 2048)) for _, k, v, _ in steps]
        parts.append(f"{pin}:{kind}:" + ",".join(f"{v}@{at:g}" for (at, _, _, _), v in zip(steps, values)))
        words.append(f"GPIO{pin}: " + ", ".join(f"{w} at {at:g} s" for at, _, _, w in steps))
    return ";".join(parts), words, problems


def test_run_seconds(env):
    try:
        return max(1, min(20, int(env.get("ESP32_TEST_SECONDS", "5"))))
    except ValueError:
        return 5


def test_run_command(image, job_name, out_dir, seconds, inputs="", pulls=False, parts=""):
    """docker run that boots the merged image in QEMU: no network, the image mounted read-only (writes go to a
    throwaway overlay in /tmp), smaller limits than a build, and killed after the given seconds. Its output is the
    serial port, then GPIO_SPLIT, QEMU's exit code, the start time and the output-pin writes."""
    return [
        "docker", "run", "--rm", "--name", job_name,
        "--network", "none",
        "--memory", "512m", "--memory-swap", "512m", "--cpus", "1.5", "--pids-limit", "64",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        # QEMU keeps snapshot=on's throwaway copy of the flash in /var/tmp, whatever TMPDIR says.
        "--tmpfs", "/tmp:rw,size=64m", "--tmpfs", "/var/tmp:rw,size=64m",
        "-v", f"{out_dir}:/work/out:ro",
        "-e", f"PB_INPUTS={inputs}",
        "-e", f"PB_PULLS={'1' if pulls else ''}",
        "-e", f"PB_PARTS={parts}",
        image,
        # QEMU gets Espressif's documented options (TEST_RUN_SCRIPT): adding -serial stdio / -monitor none / -m 4M
        # printed nothing (2026-12-22).
        "sh", "-c", TEST_RUN_SCRIPT.format(s=int(seconds)),
    ]


_TRACE = re.compile(r"@(\d+)\.(\d+):memory_region_ops_write .*?addr 0x([0-9a-f]+) value 0x([0-9a-f]+)")


def pin_changes(trace):
    """[(seconds after start, pin, level)] from the start time and pin-write lines that follow QEMU's exit code."""
    lines = trace.strip().splitlines()
    try:
        start = float(lines[1])
    except (IndexError, ValueError):
        return []
    levels, changes = {}, []
    for line in lines[2:]:
        m = _TRACE.search(line)
        if not m or int(m.group(3), 16) not in GPIO_REGS:
            continue
        t = int(m.group(1)) + int(m.group(2).ljust(6, "0")[:6]) / 1e6 - start
        how, base = GPIO_REGS[int(m.group(3), 16)]
        value = int(m.group(4), 16)
        for bit in range(32):
            pin = base + bit
            if pin > 39 or pin in FLASH_PINS:
                continue
            hit = (value >> bit) & 1
            if how == "set":
                level = hit
            elif hit:
                level = 1 if how == "on" else 0
            else:
                continue
            if levels.get(pin, 0) != level:
                levels[pin] = level
                changes.append((max(0.0, t), pin, level))
    return changes


def pin_summary(changes):
    """What each output pin did, in plain words; times are approximate (the emulator shares a server)."""
    if not changes:
        return "No output pin changed."
    out = []
    for pin in sorted({c[1] for c in changes}):
        mine = [(t, lvl) for t, p, lvl in changes if p == pin]
        highs = sum(1 for _, lvl in mine if lvl)
        line = f"GPIO{pin}: went HIGH {highs} time{'s' if highs != 1 else ''}, first at {mine[0][0]:.2f} s"
        on = [b[0] - a[0] for a, b in zip(mine, mine[1:]) if a[1] == 1 and b[1] == 0]
        off = [b[0] - a[0] for a, b in zip(mine, mine[1:]) if a[1] == 0 and b[1] == 1]
        if on and off:
            ms = lambda xs: round(sorted(xs)[len(xs) // 2] * 1000)
            line += f"; about {ms(on)} ms HIGH, {ms(off)} ms LOW each time"
        line += f"; {'HIGH' if mine[-1][1] else 'LOW'} at the end."
        out.append(line)
    return "\n".join(out) + "\nTimes are approximate: the emulator does not run at exactly the chip's speed."


def esp32_test_run(image, job_name, out_dir, seconds, run=subprocess.run, source=""):
    """What the program printed on its serial port in the first seconds, the inputs its "// test-run:" lines set, and
    what its output pins did; or a plain reason there is none."""
    if not os.path.exists(os.path.join(out_dir, ESP32_IMAGE)):
        return "No flash image was made, so the program could not be test-run."
    inputs, words, problems = test_run_inputs(source, seconds)
    parts, part_words, part_problems = test_run_parts(source)
    problems += part_problems
    try:
        proc = run(test_run_command(image, job_name, out_dir, seconds, inputs, bool(PULL_USE.search(source or "")),
                                    parts),
                   capture_output=True,
                   timeout=seconds + 30)
    except subprocess.TimeoutExpired:
        run(["docker", "kill", job_name], capture_output=True, text=True)
        return "The test run did not stop in time and was ended."
    text = (proc.stdout or b"").decode("utf-8", "replace").replace("\r", "")
    serial, _, trace = text.partition(GPIO_SPLIT)
    serial = serial.rstrip("\n") + "\n" if serial.strip() else ""
    first = trace.strip().split("\n", 1)[0].split() if trace.strip() else [str(proc.returncode)]
    qemu_rc, applied = (first or [""])[0], "noinputs" not in first
    # 137: killed at the time limit by timeout -s KILL, the normal end of a run.
    if not serial and qemu_rc not in ("0", "137", "-9"):
        return "The emulator could not start, so the program was not test-run."
    if not serial:
        serial = "The program printed nothing on its serial port.\n"
    elif len(serial) > MAX_TEST_LOG:
        serial = serial[: MAX_TEST_LOG - 40] + "\n… (output shortened)\n"
    if words and not applied:
        set_by = ("Your test-run lines were not used: this build engine's emulator is too old for inputs. "
                  "Pins read LOW.")
    elif words:
        set_by = ("Inputs set by your test-run lines (times count from the program's first read of an input):\n"
                  + "\n".join(words) + "\n" + PIN_RULE)
    else:
        set_by = ("No inputs set. " + PIN_RULE + " To set one, add a line such as "
                  "// test-run: GPIO4 LOW at 1s, HIGH at 2s  or  // test-run: GPIO34 1.2V")
    pulls = {int(p): int(v) for p, v in _PULL_LINE.findall(trace) if int(p) in INPUT_PINS}
    if pulls:
        set_by += "\nPulls your program set with pinMode() during the run: " + ", ".join(
            f"GPIO{p} {'pull-up (reads HIGH unless a test-run line sets it)' if v else 'pull-down'}"
            for p, v in sorted(pulls.items())) + "."
    if part_words:
        seen = _PART_REPORT.findall(trace)
        set_by += "\nParts added by your test-run lines:\n" + "\n".join(part_words)
        if seen:
            set_by += ("\nWhat they saw (they answer your program's Wire and pulseIn() calls; nothing else on the "
                       "bus is checked):\n" + "\n".join(seen[:8])
                       + "\nEach call to a part pauses the emulator, so a program that talks to its parts often runs "
                       "slower here than on a board.")
        else:
            set_by += "\nThe parts were not used: this build engine is too old for them."
    if problems:
        set_by += "\nNot understood:\n" + "\n".join(problems[:10])
    return serial.rstrip("\n") + PINS_MARKER + set_by + "\n\nOutput pins:\n" + pin_summary(pin_changes(trace))


def job_fqbn(job):
    """The FQBN a claimed job is built for, as compile_job picks it, or None if it names no known board."""
    if job.get("fqbn") and job.get("artifact_kind") in ARTIFACT_FILE:
        return job["fqbn"]
    return BOARDS[job["board"]][0] if job.get("board") in BOARDS else None


def image_can_build(job, prefixes):
    """Whether an image limited to these FQBN prefixes (SANDBOX_BOARDS; empty = every board) builds this job.
    A job naming no known board is left to compile_job, which says so."""
    fqbn = job_fqbn(job)
    return not prefixes or fqbn is None or any(fqbn.startswith(p) for p in prefixes)


def board_prefixes(env):
    return [p.strip() for p in env.get("SANDBOX_BOARDS", "").split(",") if p.strip()]


def hold_job(job, path):
    """Keeps a claimed build for the next worker of this run: owner-only file, the source never printed."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(job, f)


def take_held_job(path):
    """The build a previous worker kept (removing the file), or None."""
    try:
        with open(path, encoding="utf-8") as f:
            job = json.load(f)
    except (OSError, ValueError):
        return None
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return job if isinstance(job, dict) and job.get("id") and "source" in job else None


def compile_job(job, image, timeout, run=subprocess.run, env=os.environ):
    """Compiles one claimed job. Returns the arguments for firmware_worker_finish (without the key and id)."""
    board = job.get("board")
    if job.get("fqbn") and job.get("artifact_kind") in ARTIFACT_FILE:
        fqbn, kind = job["fqbn"], job["artifact_kind"]
        artifact_name = ARTIFACT_FILE[kind]
    elif board in BOARDS:
        fqbn, artifact_name, kind = BOARDS[board]
    else:
        return {"p_status": "error", "p_log": f"This build server does not know the board '{board}'."}
    if not re.fullmatch(r"[A-Za-z0-9_.:=,-]+", fqbn):
        return {"p_status": "error", "p_log": "The board's settings are not valid."}
    timeout = max(timeout, HEAVY_BOARD_TIMEOUT.get(board, 0))
    libs = library_args(job.get("libraries"))
    if libs is None:
        return {"p_status": "error", "p_log": "The project's library list is not valid."}
    work = tempfile.mkdtemp(prefix="pbjob-")
    try:
        sketch = os.path.join(work, "sketch")
        out = os.path.join(work, "out")
        os.makedirs(sketch)
        os.makedirs(out)
        os.chmod(out, 0o777)  # the container's unprivileged user writes the program here
        with open(os.path.join(sketch, "sketch.ino"), "w", encoding="utf-8") as f:
            f.write(job["source"])
        name = "pbjob-" + re.sub(r"[^a-z0-9-]", "", str(job["id"]))[:40]
        try:
            proc = run(sandbox_command(image, name, sketch, out, fqbn, libs), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            run(["docker", "kill", name], capture_output=True, text=True)
            return {"p_status": "timeout",
                    "p_log": f"Stopped after {timeout} seconds. Builds that take this long usually include a very large library."}
        log = (proc.stdout or "") + (proc.stderr or "")
        diagnostics = parse_diagnostics(log)
        program, ram = parse_sizes(log)
        artifact = os.path.join(out, artifact_name)
        if proc.returncode != 0 or not os.path.exists(artifact):
            return {"p_status": "failed", "p_log": clean_log(log), "p_diagnostics": diagnostics}
        with open(artifact, "rb") as f:
            data = f.read()
        if len(data) > MAX_ARTIFACT:
            return {"p_status": "error", "p_log": "The compiled program is larger than 4 MB, too large to keep."}
        log = clean_log(log)
        if board == "esp32" and env.get("ESP32_TEST_RUN") == "1":
            seconds = test_run_seconds(env)
            # Kept with the build log, never printed here: it is the student's program talking.
            log += TEST_RUN_HEADER.format(s=seconds) + esp32_test_run(image, name + "-run", out, seconds, run,
                                                                     source=job.get("source", ""))
        return {
            "p_status": "succeeded", "p_artifact_base64": base64.b64encode(data).decode("ascii"),
            "p_artifact_kind": kind, "p_log": log, "p_diagnostics": diagnostics,
            "p_program_bytes": program, "p_ram_bytes": ram,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


class Supabase:
    def __init__(self, url, anon_key, worker_key):
        self.base = url.rstrip("/") + "/rest/v1/rpc/"
        self.headers = {"apikey": anon_key, "Authorization": "Bearer " + anon_key, "Content-Type": "application/json"}
        self.key = worker_key

    def rpc(self, name, body):
        req = urllib.request.Request(self.base + name, data=json.dumps(body).encode(), headers=self.headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as res:
            raw = res.read()
            return json.loads(raw) if raw else None

    def claim(self):
        rows = self.rpc("firmware_worker_claim", {"p_key": self.key}) or []
        return rows[0] if rows else None

    def finish(self, job_id, result):
        self.rpc("firmware_worker_finish", {"p_key": self.key, "p_id": job_id, **result})


def should_stop(now, began, last_work, until_idle, max_run, min_run=0):
    """A cloud run ends after until_idle seconds without work, never before min_run, and always by max_run."""
    if until_idle is None:
        return False
    if now - began > max_run:
        return True
    return now - last_work > until_idle and now - began >= min_run


def until_idle_args(argv):
    """--until-idle SECONDS -> SECONDS, or None to run forever."""
    if "--until-idle" in argv:
        return int(argv[argv.index("--until-idle") + 1])
    return None


SELFTEST_SOURCE = ("#ifndef LED_BUILTIN\n#define LED_BUILTIN 2\n#endif\nvoid setup(){pinMode(LED_BUILTIN,OUTPUT);}\n"
                   "void loop(){digitalWrite(LED_BUILTIN,HIGH);delay(500);digitalWrite(LED_BUILTIN,LOW);delay(500);}\n")


def selftest(argv, env, run=subprocess.run):
    """--selftest BOARD: one Blink build through compile_job, as a claimed job would go, with no queue. Returns the
    exit code: 0 built (or handed on to the full image), 1 not."""
    hold_file = env.get("HOLD_FILE", "/tmp/protobox-held-build.json")
    job = take_held_job(hold_file) if "--resume" in argv else None
    if job is None:
        job = {"id": "selftest", "board": argv[argv.index("--selftest") + 1], "source": SELFTEST_SOURCE, "libraries": []}
    if not image_can_build(job, board_prefixes(env)):
        hold_job(job, hold_file)
        print(f"selftest {job['board']} needs the full image; handing it on", flush=True)
        return 0
    started = time.time()
    result = compile_job(job, env.get("SANDBOX_IMAGE", "protobox-compile"), int(env.get("COMPILE_TIMEOUT", "60")), run, env)
    print(f"selftest {job['board']} -> {result['p_status']} in {time.time() - started:.1f} s, "
          f"{result.get('p_program_bytes')} bytes", flush=True)
    return 0 if result["p_status"] == "succeeded" else 1


def main():
    env = os.environ
    if "--selftest" in sys.argv:
        sys.exit(selftest(sys.argv, env))
    until_idle = until_idle_args(sys.argv)
    max_run = int(env.get("MAX_RUN_SECONDS", "900"))
    min_run = int(env.get("MIN_RUN_SECONDS", "0"))
    began = last_work = time.time()
    missing = [k for k in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "WORKER_KEY") if not env.get(k)]
    if missing:
        sys.exit("Missing settings: " + ", ".join(missing))
    db = Supabase(env["SUPABASE_URL"], env["SUPABASE_ANON_KEY"], env["WORKER_KEY"])
    image = env.get("SANDBOX_IMAGE", "protobox-compile")
    timeout = int(env.get("COMPILE_TIMEOUT", "60"))
    prefixes = board_prefixes(env)
    hold_file = env.get("HOLD_FILE", "/tmp/protobox-held-build.json")
    held = take_held_job(hold_file) if "--resume" in sys.argv else None
    idle = 2
    print("ProtoBox build worker started", flush=True)
    while True:
        if held:
            job, held = held, None
        else:
            try:
                job = db.claim()
            except (urllib.error.URLError, OSError, ValueError) as e:
                print(f"queue unreachable: {e}; retrying in 15 s", flush=True)
                time.sleep(15)
                continue
        if job and not image_can_build(job, prefixes):
            # Claimed, so it stays this run's: the next step loads the full image and builds it first (--resume).
            hold_job(job, hold_file)
            print(f"build {job['id']} {job.get('board')} needs the full image; handing it on", flush=True)
            return
        if not job:
            now = time.time()
            if should_stop(now, began, last_work, until_idle, max_run, min_run):
                print("no more builds; this run ends", flush=True)
                return
            time.sleep(idle)
            idle = min(idle + 1, 5)
            continue
        idle = 2
        last_work = time.time()
        started = time.time()
        result = compile_job(job, image, timeout)
        for attempt in range(3):
            try:
                db.finish(job["id"], result)
                break
            except (urllib.error.URLError, OSError, ValueError) as e:
                print(f"could not report build {job['id']}: {e}", flush=True)
                time.sleep(5 * (attempt + 1))
        last_work = time.time()
        # Never log the source: it is the student's work.
        print(f"build {job['id']} {job['board']} -> {result['p_status']} in {time.time() - started:.1f} s", flush=True)


if __name__ == "__main__":
    main()
