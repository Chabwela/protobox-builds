# Parts for the ESP32 test run (ADR 0041): I2C devices that answer the program's own Wire calls, and an HC-SR04 that
# answers pulseIn(). The same models as the browser simulator (tool/sim/src/i2c.ts, engine.ts hcSr04EchoSeconds),
# in Python so gdb can run them. No gdb here: esp32_inputs.py calls these, and esp32_parts_test.py tests them.
#
# A part exists only when the student declares it with a "// test-run:" line (worker.py parses them into PB_PARTS):
#   lcd:27          16x2 LCD behind a PCF8574 backpack at 0x27
#   oled:3c         SSD1306 128x64 OLED at 0x3C
#   mpu:68:30       MPU-6050 at 0x68, tilted 30 degrees about X
#   hcsr04:18:50    HC-SR04 echo on GPIO18, obstacle at 50 cm
# An address with no part does not answer (NACK), as on a board.
import math

SSD1306_ARGS = {0x20: 1, 0x21: 2, 0x22: 2, 0x81: 1, 0x8D: 1, 0xA8: 1, 0xD3: 1, 0xD5: 1, 0xD9: 1, 0xDA: 1, 0xDB: 1,
                0xA3: 2, 0x26: 6, 0x27: 6, 0x29: 5, 0x2A: 5}


class Lcd1602:
    """HD44780 behind a PCF8574: P0 RS, P1 RW, P2 EN, P3 backlight, P4-P7 data. A nibble is latched when EN falls."""

    kind = "LCD1602"

    def __init__(self, address=0x27):
        self.address = address
        self.ddram = bytearray(b" " * 0x80)
        self.backlight = self.display_on = False
        self.addr, self.increment, self.four_bit, self.high, self.last = 0, True, False, None, 0
        self.cgram = False

    def begin(self, write):
        pass

    def write(self, port):
        self.backlight = bool(port & 0x08)
        en_fell = (self.last & 0x04) and not (port & 0x04)
        self.last = port
        if en_fell:
            self._nibble(port >> 4, bool(port & 0x01))
        return True

    def read(self):
        return self.last

    def _nibble(self, n, rs):
        if not self.four_bit:
            self._byte(n << 4, rs)
        elif self.high is None:
            self.high = n
        else:
            v, self.high = (self.high << 4) | n, None
            self._byte(v, rs)

    def _byte(self, v, rs):
        if rs:
            if not self.cgram:
                self.ddram[self.addr] = v
                self.addr = (self.addr + (1 if self.increment else 0x7F)) & 0x7F
            return
        if v & 0x80:
            self.addr, self.cgram = v & 0x7F, False
        elif v & 0x40:
            self.cgram = True
        elif v & 0x20:
            self.four_bit, self.high = not (v & 0x10), None
        elif v & 0x10:
            pass
        elif v & 0x08:
            self.display_on = bool(v & 0x04)
        elif v & 0x04:
            self.increment = bool(v & 0x02)
        elif v & 0x02:
            self.addr, self.cgram = 0, False
        elif v & 0x01:
            self.ddram[:] = b" " * 0x80
            self.addr, self.increment, self.cgram = 0, True, False

    def lines(self):
        if not self.display_on:
            return ("", "")
        text = lambda b: "".join(chr(c) if 0x20 <= c < 0x7F else "?" for c in b).rstrip()
        return (text(self.ddram[0x00:0x10]), text(self.ddram[0x40:0x50]))

    def describe(self):
        a, b = self.lines()
        if not self.display_on:
            return "display off"
        return f"shows \u201c{a}\u201d / \u201c{b}\u201d, backlight {'on' if self.backlight else 'off'}"


class Ssd1306:
    """128x64 SSD1306 on I2C, as the Adafruit SSD1306 library drives it."""

    kind = "SSD1306"

    def __init__(self, address=0x3C):
        self.address = address
        self.ram = bytearray(128 * 8)
        self.display_on = self.inverted = False
        self.control, self.continuous, self.cmd = None, True, []
        self.mode, self.col, self.col_start, self.col_end = 2, 0, 0, 127
        self.page, self.page_start, self.page_end = 0, 0, 7

    def begin(self, write):
        self.control = None

    def write(self, b):
        if self.control is None:
            self.continuous = not (b & 0x80)
            self.control = "data" if b & 0x40 else "command"
            return True
        if self.control == "data":
            self._data(b)
        else:
            self._command(b)
        if not self.continuous and not self.cmd:
            self.control = None
        return True

    def read(self):
        return 0x03 if self.display_on else 0x43

    def _data(self, b):
        self.ram[self.page * 128 + self.col] = b
        if self.mode == 2:
            self.col = min(127, self.col + 1)
        elif self.mode == 0:
            if self.col < self.col_end:
                self.col += 1
            else:
                self.col = self.col_start
                self.page = self.page + 1 if self.page < self.page_end else self.page_start
        else:
            if self.page < self.page_end:
                self.page += 1
            else:
                self.page = self.page_start
                self.col = self.col + 1 if self.col < self.col_end else self.col_start

    def _command(self, b):
        self.cmd.append(b)
        if len(self.cmd) <= SSD1306_ARGS.get(self.cmd[0], 0):
            return
        c, args, self.cmd = self.cmd[0], self.cmd[1:], []
        if c == 0x20:
            self.mode = args[0] & 3
        elif c == 0x21:
            self.col_start, self.col_end = args[0] & 127, args[1] & 127
            self.col = self.col_start
        elif c == 0x22:
            self.page_start, self.page_end = args[0] & 7, args[1] & 7
            self.page = self.page_start
        elif c in (0xAE, 0xAF):
            self.display_on = c == 0xAF
        elif c in (0xA6, 0xA7):
            self.inverted = c == 0xA7
        elif 0xB0 <= c <= 0xB7:
            self.page = c & 7
        elif c <= 0x0F:
            self.col = (self.col & 0xF0) | c
        elif 0x10 <= c <= 0x1F:
            self.col = ((c & 0x0F) << 4) | (self.col & 0x0F)

    def lit(self):
        if not self.display_on:
            return 0
        on = sum(bin(b).count("1") for b in self.ram)
        return 128 * 64 - on if self.inverted else on

    def describe(self):
        return f"{self.lit()} pixels lit" if self.display_on else "display off"


class Mpu6050:
    """MPU-6050 register file: WHO_AM_I 0x68, auto-incrementing reads, tilted [tilt] degrees about X."""

    kind = "MPU-6050"

    def __init__(self, address=0x68, tilt=0.0):
        self.address, self.tilt = address, tilt
        self.regs = bytearray(128)
        self.regs[0x75], self.regs[0x6B] = 0x68, 0x40
        self.pointer, self.fresh, self.reads = 0, False, 0

    def begin(self, write):
        self.fresh = write

    def write(self, b):
        if self.fresh:
            self.pointer, self.fresh = b & 0x7F, False
            return True
        if self.pointer == 0x6B and b & 0x80:
            self.regs[:] = bytes(128)
            self.regs[0x75], self.regs[0x6B] = 0x68, 0x40
        elif self.pointer != 0x75:
            self.regs[self.pointer] = b
        self.pointer = (self.pointer + 1) & 0x7F
        return True

    def read(self):
        if self.pointer == 0x3B:
            self._latch()
            self.reads += 1
        v = self.regs[self.pointer]
        self.pointer = (self.pointer + 1) & 0x7F
        return v

    def _latch(self):
        a_lsb = 16384 / (1 << ((self.regs[0x1C] >> 3) & 3))
        r = math.radians(self.tilt)

        def put(reg, v):
            n = max(-32768, min(32767, round(v))) & 0xFFFF
            self.regs[reg], self.regs[reg + 1] = n >> 8, n & 0xFF

        put(0x3B, 0)
        put(0x3D, math.sin(r) * a_lsb)
        put(0x3F, math.cos(r) * a_lsb)
        put(0x41, (25 - 36.53) * 340)
        for reg in (0x43, 0x45, 0x47):
            put(reg, 0)

    def describe(self):
        return f"tilted {self.tilt:g}\u00b0, 25 \u00b0C, still; its readings were read {self.reads} times"


class Bus:
    """Answers Wire's transactions: (ok, bytes read)."""

    def __init__(self, devices):
        self.devices = {d.address: d for d in devices}
        self.used = set()

    def write(self, address, data):
        d = self.devices.get(address)
        if d is None:
            return False
        self.used.add(address)
        d.begin(True)
        for b in data:
            d.write(b)
        return True

    def read(self, address, n):
        d = self.devices.get(address)
        if d is None:
            return None
        self.used.add(address)
        d.begin(False)
        return bytes(d.read() & 0xFF for _ in range(n))


class HcSr04:
    """The echo pulse pulseIn() measures: 58 us per cm (2-400 cm), as tool/sim's hcSr04EchoSeconds."""

    def __init__(self, echo, cm):
        self.echo, self.cm, self.answered = echo, cm, 0

    def pulse(self, pin, state, timeout_us):
        """Microseconds for pulseIn(pin, state, timeout), or None when this is not the echo pin."""
        if pin != self.echo:
            return None
        self.answered += 1
        if not state:
            return 0
        us = round(self.cm * 58) if 2 <= self.cm <= 400 else 38000
        return us if us <= timeout_us else 0

    def describe(self):
        return f"obstacle at {self.cm:g} cm; pulseIn() on GPIO{self.echo} was answered {self.answered} times"


def parse(spec):
    """PB_PARTS -> (Bus, HcSr04 or None). Only numbers reach here (worker.py validates the test-run lines)."""
    devices, sonar = [], None
    for part in filter(None, (spec or "").split(";")):
        f = part.split(":")
        if f[0] == "lcd":
            devices.append(Lcd1602(int(f[1], 16)))
        elif f[0] == "oled":
            devices.append(Ssd1306(int(f[1], 16)))
        elif f[0] == "mpu":
            devices.append(Mpu6050(int(f[1], 16), float(f[2])))
        elif f[0] == "hcsr04":
            sonar = HcSr04(int(f[1]), float(f[2]))
    return Bus(devices), sonar


def report(bus, sonar):
    """One line per declared part, for the log ("part 0x27 LCD1602 shows ...")."""
    lines = [f"part 0x{a:02X} {d.kind} {d.describe()}{'' if a in bus.used else ' (the program never used it)'}"
             for a, d in sorted(bus.devices.items())]
    if sonar:
        lines.append(f"part HC-SR04 {sonar.describe()}")
    return "".join(line + "\n" for line in lines)
