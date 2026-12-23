# ESP32 test-run inputs (ADR 0036). Runs inside the ESP32 core's own gdb (xtensa-esp32-elf-gdb), attached to Espressif
# QEMU's gdb stub, in the test-run container. Espressif QEMU's GPIO model reads 0 and its SENS block (the ADC) is not
# implemented, so analogRead() waits forever. Here, whenever the program reads GPIO_IN, GPIO_IN1 or an ADC result
# register, gdb stops just after the load and sets the register it loaded into to what the student scheduled with
# "// test-run:" lines (parsed by worker.py into PB_INPUTS). Nothing else in the program is touched.
#
# PB_INPUTS: "4:d:1@0,0@1;34:a:1241@0,4095@2". Per pin: d (digital, 0/1) or a (analog, 12-bit), then value@seconds.
# Seconds count from the program's first read of an input, so they follow the program, not how fast the emulator
# booted. A digital pin reads the opposite of its first step until that step (so "LOW at 1s" is a released button
# pressed at 1 s). QEMU keeps no IO_MUX or RTC_IO writes, so a pull-up cannot be read back from the chip; instead gdb
# stops in the program's own pinMode() calls (the core's __pinMode, ESP32 core 3.0.7, esp32-hal-gpio.c) and notes
# INPUT_PULLUP (0x05) and INPUT_PULLDOWN (0x09). A pin with nothing scheduled reads HIGH with a pull-up and LOW
# otherwise. Each pull the program sets during the run is written to /tmp/pulls ("pull 4 1"), for the log.
#
# Parts (ADR 0041): with PB_PARTS set, gdb also stops in the ESP32 core's I2C calls (i2cWrite, i2cRead,
# i2cWriteReadNonStop, esp32-hal-i2c-ng.c, core 3.0.7) and in pulseIn() (wiring_pulse.c). For I2C it answers from the
# device models in esp32_parts.py, writes what was read into the program's buffer, puts the result in a2 and returns
# from the call; an address with no part answers ESP_FAIL, so Wire reports a NACK. pulseIn() on the HC-SR04's echo pin
# returns the echo time; on any other pin it runs as compiled. What the parts saw goes to /tmp/parts for the log.
import os
import sys
import time

import gdb

sys.path.insert(0, os.path.dirname(os.path.abspath(globals().get("__file__", "/opt/protobox/esp32_inputs.py"))))
try:
    import esp32_parts
except ImportError:  # an image with the inputs script but not the parts
    esp32_parts = None

IN0, IN1 = 0x3FF4403C, 0x3FF44040  # GPIO_IN_REG (GPIO0-31), GPIO_IN1_REG (GPIO32-39)
# SENS_SAR_MEAS_START1/2: the program writes the channel (SARn_EN_PAD, bits 19-30) and waits for DONE (bit 16), with
# the 12-bit result in bits 0-15 (ESP32 Technical Reference Manual, SAR ADC).
ADC1, ADC2 = 0x3FF48854, 0x3FF48894
ADC1_PINS = {0: 36, 1: 37, 2: 38, 3: 39, 4: 32, 5: 33, 6: 34, 7: 35}
ADC2_PINS = {0: 4, 1: 0, 2: 2, 3: 15, 4: 13, 5: 12, 6: 14, 7: 27, 8: 25, 9: 26}

def parse(spec):
    pins = {}
    for part in filter(None, spec.split(";")):
        pin, kind, steps = part.split(":")
        pins[int(pin)] = (kind, sorted((float(t), int(v)) for v, t in (s.split("@") for s in steps.split(","))))
    return pins


SCHEDULE = parse(os.environ.get("PB_INPUTS", ""))
inferior = gdb.selected_inferior()
_start = None


def now():
    global _start
    if _start is None:
        _start = time.monotonic()
    return time.monotonic() - _start


def scheduled(pin, t):
    """(kind, value) set for [pin] at [t], or None."""
    if pin not in SCHEDULE:
        return None
    kind, steps = SCHEDULE[pin]
    value = 1 - steps[0][1] if kind == "d" and steps[0][0] > t else None
    for at, v in steps:
        if at <= t:
            value = v
    return None if value is None else (kind, value)


# pin -> 1 (pull-up) or 0 (pull-down), as the program's pinMode() calls left it; and every pull it set during the run.
PULLS = {}
SEEN = {}
PULLUP, PULLDOWN, INPUT, OUTPUT = 0x04, 0x08, 0x01, 0x02


def pull_for(mode):
    """1, 0 or None: what a pinMode() mode leaves on an input pin (esp32-hal-gpio.h bits)."""
    if not mode & INPUT or mode & OUTPUT:
        return None
    if mode & PULLUP:
        return 1
    if mode & PULLDOWN:
        return 0
    return None


def note_pull(pin, mode):
    p = pull_for(mode)
    if p is None:
        PULLS.pop(pin, None)
    else:
        PULLS[pin] = SEEN[pin] = p
    try:
        with open("/tmp/pulls", "w") as f:
            f.write("".join("pull %d %d\n" % kv for kv in sorted(SEEN.items())))
    except OSError:
        pass


def level(pin, t):
    s = scheduled(pin, t)
    if s is None:
        return PULLS.get(pin, 0)
    kind, value = s
    return value if kind == "d" else int(value >= 2048)


def adc_value(pin, t):
    s = scheduled(pin, t)
    if s is None:
        return 0
    kind, value = s
    return value if kind == "a" else (4095 if value else 0)


_insns = {}


def access(pc):
    """('load' or 'store', register) for the instruction just before [pc]: L32I/S32I (3 bytes), L32I.N/S32I.N (2)."""
    if pc in _insns:
        return _insns[pc]
    b = inferior.read_memory(pc - 3, 3).tobytes()
    wide = b[0] | b[1] << 8 | b[2] << 16
    narrow = b[1] | b[2] << 8
    found = None
    if wide & 0xF == 2 and (wide >> 12) & 0xF in (2, 6):
        found = ("load" if (wide >> 12) & 0xF == 2 else "store", "a%d" % ((wide >> 4) & 0xF))
    elif narrow & 0xF in (8, 9):
        found = ("load" if narrow & 0xF == 8 else "store", "a%d" % ((narrow >> 4) & 0xF))
    _insns[pc] = found
    return found


def pc():
    return int(gdb.parse_and_eval("$pc"))


class GpioIn(gdb.Breakpoint):
    def __init__(self, addr, base):
        super().__init__("*(unsigned int *)%d" % addr, gdb.BP_WATCHPOINT, gdb.WP_READ, internal=True)
        self.base = base

    def stop(self):
        a = access(pc())
        if a and a[0] == "load":
            t = now()
            word = 0
            for bit in range(32 if self.base == 0 else 8):
                word |= level(self.base + bit, t) << bit
            gdb.execute("set $%s = %d" % (a[1], word))
        return False  # never pause the program


class Adc(gdb.Breakpoint):
    """A store selects the channel; a load gets DONE and the reading scheduled for that channel's pin."""

    def __init__(self, addr, pins):
        super().__init__("*(unsigned int *)%d" % addr, gdb.BP_WATCHPOINT, gdb.WP_ACCESS, internal=True)
        self.pins = pins
        self.channel = None

    def stop(self):
        a = access(pc())
        if not a:
            return False
        if a[0] == "store":
            pads = ((int(gdb.parse_and_eval("$" + a[1])) & 0xFFFFFFFF) >> 19) & 0xFFF
            if pads:
                self.channel = (pads & -pads).bit_length() - 1
            return False
        pin = self.pins.get(self.channel)
        value = adc_value(pin, now()) if pin is not None else 0
        gdb.execute("set $%s = %d" % (a[1], (1 << 16) | value))
        return False


class PinMode(gdb.Breakpoint):
    """Just after __pinMode's ENTRY (3 bytes), where the windowed ABI has pin in a2 and mode in a3."""

    def __init__(self, addr):
        super().__init__("*%d" % (addr + 3), internal=True)

    def stop(self):
        note_pull(int(gdb.parse_and_eval("$a2")) & 0xFF, int(gdb.parse_and_eval("$a3")) & 0xFF)
        return False


def pin_mode_address():
    try:
        return int(gdb.parse_and_eval("(unsigned int)&__pinMode"))
    except gdb.error:
        return None


def reg(name):
    return int(gdb.parse_and_eval("$" + name)) & 0xFFFFFFFF


def word(addr):
    b = inferior.read_memory(addr, 4).tobytes()
    return b[0] | b[1] << 8 | b[2] << 16 | b[3] << 24


class Skip(gdb.Breakpoint):
    """Just after a function's ENTRY (3 bytes). [answer] returns the value to return, or None to let the function run;
    then gdb puts it in a2 and jumps to the function's own RETW, which returns to the caller as the function would."""

    def __init__(self, addr, answer):
        super().__init__("*%d" % (addr + 3), internal=True)
        self.addr, self.answer, self.frame, self.ret = addr, answer, None, None

    def _learn(self):
        # Read when first hit: by then the flash cache maps the code. ENTRY a1, imm: 0x36 0x?1 ..., frame imm*8.
        b = inferior.read_memory(self.addr, 3).tobytes()
        w = b[0] | b[1] << 8 | b[2] << 16
        self.frame = (w >> 12) * 8 if b[0] == 0x36 else None
        arch = gdb.selected_frame().architecture()
        for insn in arch.disassemble(self.addr, count=600):
            if insn["asm"].split()[0] in ("retw", "retw.n"):
                self.ret = insn["addr"]
                break

    def stop(self):
        if self.ret is None:
            self._learn()
        if self.ret is None or self.frame is None:
            return False  # could not find how to return: the call runs as compiled
        try:
            value = self.answer(self)
        except Exception:  # noqa: BLE001 - an exception here would stop the program; the call runs as compiled instead
            value = None
        if value is not None:
            gdb.execute("set $a2 = %d" % (value & 0xFFFFFFFF))
            gdb.execute("set $pc = %d" % self.ret)
        return False

    def stack_arg(self, n):
        """The program's [n]th argument after the sixth (a2-a7), from its caller's stack."""
        return word(reg("a1") + self.frame + 4 * n)


ESP_OK, ESP_FAIL = 0, -1
MAX_WRITE = 4096  # bytes gdb reads from one call; Wire's buffer is far smaller, so a longer write is refused
BUS, SONAR = (esp32_parts.parse(os.environ.get("PB_PARTS", "")) if esp32_parts else (None, None))


def write_parts():
    try:
        with open("/tmp/parts", "w", encoding="utf-8") as f:
            f.write(esp32_parts.report(BUS, SONAR))
    except (OSError, ValueError):
        pass


def put_read(buff, data, count_at):
    if data:
        inferior.write_memory(buff, data)
    if count_at:
        inferior.write_memory(count_at, len(data or b"").to_bytes(4, "little"))


def i2c_write(bp):
    if reg("a5") > MAX_WRITE:
        return ESP_FAIL
    data = inferior.read_memory(reg("a4"), reg("a5")).tobytes() if reg("a5") else b""
    ok = BUS.write(reg("a3") & 0x3FF, data)
    write_parts()
    return ESP_OK if ok else ESP_FAIL


def i2c_read(bp):
    data = BUS.read(reg("a3") & 0x3FF, min(reg("a5"), 256))
    put_read(reg("a4"), data, reg("a7"))
    write_parts()
    return ESP_FAIL if data is None else ESP_OK


def i2c_write_read(bp):
    addr, wsize = reg("a3") & 0x3FF, reg("a5")
    if wsize > MAX_WRITE:
        put_read(reg("a6"), None, bp.stack_arg(1))
        return ESP_FAIL
    wdata = inferior.read_memory(reg("a4"), wsize).tobytes() if wsize else b""
    data = BUS.read(addr, min(reg("a7"), 256)) if BUS.write(addr, wdata) else None
    put_read(reg("a6"), data, bp.stack_arg(1))
    write_parts()
    return ESP_FAIL if data is None else ESP_OK


def pulse_in(bp):
    us = SONAR.pulse(reg("a2") & 0xFF, reg("a3") & 0xFF, reg("a4"))
    if us is not None:
        write_parts()
    return us


def address(name):
    try:
        return int(gdb.parse_and_eval("(unsigned int)&" + name))
    except gdb.error:
        return None


gdb.execute("set pagination off")
GpioIn(IN0, 0)
GpioIn(IN1, 32)
Adc(ADC1, ADC1_PINS)
Adc(ADC2, ADC2_PINS)
if pin_mode_address() is not None:
    PinMode(pin_mode_address())
if BUS is not None and (BUS.devices or SONAR):
    write_parts()
    hooks = [("i2cWrite", i2c_write), ("i2cRead", i2c_read), ("i2cWriteReadNonStop", i2c_write_read)]
    for name, answer in hooks + ([("pulseIn", pulse_in)] if SONAR else []):
        if address(name) is not None:
            Skip(address(name), answer)
