"""RFLink transmit plugins re-implemented as pulse trains for ESPHome.

Each ``_tx_*`` function follows the transmit code of the matching RFLink
plugin (parsing of the ``10;...;`` command and timing of every edge), so the
ESP sends what the RFLink gateway would have sent. Order and parsing quirks
(fixed character positions, partial name matches) are kept on purpose: a
command accepted by the gateway gives the same signal here.

Ported from the RFLink Gateway plugins (couin3/RFLink, Plugins/Plugin_0xx.c)
- (c) 2015..2016 Stuntteam, portions (c) 2010..2015 Paul Tonkes, and the
plugin authors. RFLink Gateway license: see LICENSE-RFLink.txt next to this
file. Plugins without a working transmit routine there (Mertik, Somfy RTS,
...) are not available.

Output: signed durations in µs (marks > 0, spaces < 0) of the complete
transmission, RFLink's own repetitions included.
"""

from __future__ import annotations

import time
from collections.abc import Callable

# Command values of RFLink's str2cmd().
VALUE_PAIR = 44
VALUE_ALLOFF = 55
VALUE_OFF = 74
VALUE_ON = 75
VALUE_DIM = 76
VALUE_BRIGHT = 77
VALUE_UP = 78
VALUE_DOWN = 79
VALUE_STOP = 80
VALUE_CONFIRM = 81
VALUE_LIMIT = 82
VALUE_ALLON = 141
_COMMANDS = {
    "ON": VALUE_ON,
    "OFF": VALUE_OFF,
    "ALLON": VALUE_ALLON,
    "ALLOFF": VALUE_ALLOFF,
    "PAIR": VALUE_PAIR,
    "DIM": VALUE_DIM,
    "BRIGHT": VALUE_BRIGHT,
    "UP": VALUE_UP,
    "DOWN": VALUE_DOWN,
    "STOP": VALUE_STOP,
    "CONFIRM": VALUE_CONFIRM,
    "LIMIT": VALUE_LIMIT,
}
U32 = 0xFFFFFFFF
MIN_DURATION = 50
MAX_DURATION = 100_000


class _Buffer:
    """The gateway's serial input buffer (a C string that plugins edit)."""

    def __init__(self, command: str) -> None:
        text = command.strip().removesuffix(";")  # the gateway drops it
        self.data = bytearray(text.encode("ascii", "replace")) + bytearray(160)

    def __getitem__(self, index: int) -> int:
        return self.data[index]

    def __setitem__(self, index: int, value: int | str) -> None:
        self.data[index] = ord(value) if isinstance(value, str) else value & 0xFF

    def text(self, index: int) -> str:
        end = self.data.index(0, index)
        return self.data[index:end].decode("ascii", "replace")

    def ncase(self, index: int, name: str, length: int) -> bool:
        """strncasecmp(buffer + index, name, length) == 0."""
        return self.text(index)[:length].lower() == name[:length].lower()

    def str2int(self, index: int) -> int:
        return strtoul(self.text(index), 0)

    def str2cmd(self, index: int) -> int:
        return str2cmd(self.text(index))


def strtoul(text: str, base: int) -> int:
    """C strtoul(): leading digits only, base 0 = 0x hex / 0 octal / decimal."""
    text = text.lstrip(" \t")
    if base in (0, 16) and text[:2].lower() == "0x":
        text, base = text[2:], 16
    elif base == 0:
        base = 8 if text[:1] == "0" else 10
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"[:base]
    value = 0
    for char in text.lower():
        if char not in digits:
            break
        value = value * base + digits.index(char)
    return value & U32


def str2cmd(text: str) -> int:
    return _COMMANDS.get(text.upper(), 0)


class _Wave:
    """digitalWrite() / delayMicroseconds() recorder."""

    def __init__(self) -> None:
        self.pulses: list[int] = []
        self.level = 0
        self.acc = 0

    def write(self, level: int) -> None:
        level = 1 if level else 0
        if level != self.level:
            if self.acc:
                self.pulses.append(self.acc if self.level else -self.acc)
                self.acc = 0
            elif self.pulses and (self.pulses[-1] > 0) == bool(level):
                # zero-length level: the previous one goes on
                self.acc = abs(self.pulses.pop())
            self.level = level

    def wait(self, us: int) -> None:
        self.acc += max(0, int(us))

    def high(self, us: int) -> None:
        self.write(1)
        self.wait(us)

    def low(self, us: int) -> None:
        self.write(0)
        self.wait(us)

    def result(self) -> list[int]:
        self.write(0)  # close the last level
        out = self.pulses
        while out and out[0] < 0:  # the line rests low before sending
            out.pop(0)
        while out and out[-1] < 0:
            out.pop()
        # Limits of the ESPHome transmitter: 50 µs to 100 ms per duration
        # (longer pauses between repetitions are only silence).
        return [
            (1 if v > 0 else -1) * min(MAX_DURATION, max(MIN_DURATION, abs(v)))
            for v in out
        ]


def _raw_send(
    wave: _Wave,
    pulses: dict[int, int],
    number: int,
    repeats: int,
    delay_ms: int,
    multiply: int = 1,
) -> None:
    """RawSendRF(): Pulses[1..Number] as mark / space pairs, Pulses[Number]=1."""
    pulses = dict(pulses)
    pulses[number] = 1
    for repeat in range(repeats):
        x = 1
        while x < number:
            wave.high(
                (pulses.get(x, 0) // multiply) * multiply
                if multiply > 1
                else pulses.get(x, 0)
            )
            wave.low(
                (pulses.get(x + 1, 0) // multiply) * multiply
                if multiply > 1
                else pulses.get(x + 1, 0)
            )
            x += 2
        if repeat + 1 < repeats:
            wave.low(delay_ms * 1000)


def _home_letter(value: int, upper_limit: int, lower_limit: int) -> int | None:
    """KAKU style house code A..P from a character value (None if invalid)."""
    value &= 0xFF
    if value < upper_limit:
        return (value - ord("A")) & 0xFF
    if value < lower_limit:
        return (value - ord("a")) & 0xFF
    return None


# --------------------------------------------------------------- plugin 003


def _arc_send(wave: _Wave, bitstream: int) -> None:
    fpulse, fretrans = 360, 8
    for _ in range(fretrans + 1):
        buff = bitstream & U32
        for _bit in range(12):
            bit = buff & 1
            buff >>= 1
            if not bit:
                wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse)
                wave.low(fpulse * 3)
            else:
                wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse * 3)
                wave.low(fpulse)
        wave.high(fpulse), wave.low(fpulse * 31)


def _narc_send(wave: _Wave, bitstream: int) -> None:
    fpulse, fretrans = 190, 7
    for _ in range(fretrans + 1):
        buff = bitstream & U32
        for _bit in range(12):
            bit = buff & 1
            buff >>= 1
            if not bit:
                wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse)
                wave.low(fpulse * 3)
            else:
                wave.high(fpulse * 3), wave.low(fpulse), wave.high(fpulse * 3)
                wave.low(fpulse)
        wave.high(fpulse), wave.low(fpulse * 31)


def _tristate_send(wave: _Wave, bitstream: int) -> None:
    fpulse, fretrans = 360, 8
    buff = 0
    for _ in range(12):  # reverse the 2-bit groups
        buff = ((buff << 2) | (bitstream & 3)) & U32
        bitstream >>= 2
    bitstream = buff
    for _ in range(fretrans + 1):
        buff = bitstream
        for _bit in range(12):
            bit = buff & 3
            buff >>= 2
            if bit == 0:
                wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse)
                wave.low(fpulse * 3)
            elif bit == 1:
                wave.high(fpulse * 3), wave.low(fpulse), wave.high(fpulse * 3)
                wave.low(fpulse)
            else:
                wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse * 3)
                wave.low(fpulse)
        wave.high(fpulse), wave.low(fpulse * 31)


def _decimal_address(
    buf: _Buffer, x: int, hex_letters: bool = False
) -> tuple[int, int]:
    """Address digits until ';' (Address*10 + digit), returns (address, next x)."""
    address = 0
    while True:
        c = buf[x]
        x += 1
        if c == ord(";") or c == 0:
            if c == 0:  # the C loop would run past the end: stop here
                x -= 1
            break
        if ord("0") <= c <= ord("9"):
            address = (address * 10 + c - ord("0")) & 0xFF
        if hex_letters and ord("a") <= c <= ord("f"):
            address = (address + c - ord("a") + 10) & 0xFF
        if hex_letters and ord("A") <= c <= ord("F"):
            address = (address + c - ord("A") + 10) & 0xFF
    return address, x


def _ab400d_bits(home: int, address: int, on: bool) -> int:
    housecode = (~home) & 0x1F
    bitstream = 0
    if 1 <= address <= 5:
        bitstream = housecode | (0x3C0, 0x3A0, 0x360, 0x2E0, 0x1E0)[address - 1]
        bitstream |= 0x800 if on else 0x400
    return bitstream


def _tx_003(buf: _Buffer, wave: _Wave) -> bool:
    if buf.ncase(3, "KAKU;", 5):
        if buf[14] != ord(";"):
            return False
        buf[10], buf[11], buf[14] = "0", "x", 0
        home = _home_letter(buf.str2int(10), 0x51, 0x71)
        if home is None:
            return False
        address, x = _decimal_address(buf, 15, hex_letters=True)
        command = 1 if buf.str2cmd(x) == VALUE_ON else 0
        bitstream = (home | ((address - 1) << 4)) & U32
        bitstream |= 0x600 | (command << 11)
        _arc_send(wave, bitstream)
        return True
    if buf.ncase(3, "AB400D;", 7) or buf.ncase(3, "Impuls;", 7):
        impuls = buf.ncase(3, "Impuls;", 7)
        if buf[16] != ord(";"):
            return False
        buf[12], buf[13], buf[16] = "0", "x", 0
        home = _home_letter(buf.str2int(12), 0x61, 0x81)
        if home is None:
            return False
        address, x = _decimal_address(buf, 17)
        if not 1 <= address <= 5:
            # The gateway would send an empty frame: refuse instead.
            return False
        bitstream = _ab400d_bits(home, address, buf.str2cmd(x) == VALUE_ON)
        (_tristate_send if impuls else _arc_send)(wave, bitstream)
        return True
    if buf.ncase(3, "PT2262;", 7):
        if buf[16] != ord(";"):
            return False
        buf[12], buf[13], buf[16] = "0", "x", 0
        if _home_letter(buf.str2int(12), 0x61, 0x81) is None:
            return False
        _address, x = _decimal_address(buf, 17)
        bitstream = 0x100 if buf.str2cmd(x) == VALUE_ON else 0
        _narc_send(wave, bitstream)
        return True
    if buf.ncase(3, "TriState;", 9):
        if buf[18] != ord(";"):
            return False
        buf[10], buf[11], buf[18] = "0", "x", 0
        bitstream = (buf.str2int(10) << 4) & U32
        address, x = _decimal_address(buf, 19)
        address &= 3
        if buf.str2cmd(x) == VALUE_ON:
            bitstream |= {0: 0xB, 1: 0xC, 2: 0x1}.get(address, 0)
        else:
            bitstream |= {0: 0xC, 1: 0xE, 2: 0x4}.get(address, 0)
        _tristate_send(wave, bitstream)
        return True
    return False


# --------------------------------------------------------------- plugin 004


def _ac_send(wave: _Wave, data: int, cmd: int) -> None:
    pulse, retrans = 260, 5
    bitstream = 0
    for _ in range(32):
        bitstream = ((bitstream << 1) | (data & 1)) & U32
        data >>= 1
    command = 0
    if cmd != 0xFF:
        for _ in range(4):
            command = ((command << 1) | (cmd & 1)) & 0xFF
            cmd >>= 1
        cmd = command
    for _ in range(retrans):
        data = bitstream
        dim = cmd
        wave.high(335), wave.low(pulse * 10 + (pulse >> 1))
        for i in range(32):
            if i == 27 and cmd != 0xFF:
                wave.high(pulse), wave.low(pulse), wave.high(pulse), wave.low(pulse)
            elif data & 1 == 0:
                wave.high(pulse), wave.low(pulse), wave.high(pulse)
                wave.low(pulse * 5)
            else:
                wave.high(pulse), wave.low(pulse * 5), wave.high(pulse)
                wave.low(pulse)
            data >>= 1
        if cmd != 0xFF:
            for _ in range(4):
                if dim & 1 == 0:
                    wave.high(pulse), wave.low(pulse), wave.high(pulse)
                    wave.low(pulse * 5)
                else:
                    wave.high(pulse), wave.low(pulse * 5), wave.high(pulse)
                    wave.low(pulse)
                dim >>= 1
        wave.high(pulse), wave.low(pulse * 40)


def _tx_004(buf: _Buffer, wave: _Wave) -> bool:
    tokens = [t for t in buf.text(0).split(";") if t]
    if len(tokens) != 5:
        return False
    head, name, ident, switch, cmd = tokens
    if head[:2] != "10" or name[:7].lower() != "newkaku":
        return False
    ident = ident[3:] if ident[:3].upper() == "ID=" else ident
    if (
        len(ident) > 8
        or not ident
        or any(c not in "0123456789abcdefABCDEF" for c in ident)
    ):
        return False
    id_bits = int(ident, 16) & 0x03FFFFFF
    switch = switch[7:] if switch[:7].upper() == "SWITCH=" else switch
    if (
        not switch
        or len(switch) > 2
        or any(c not in "0123456789abcdefABCDEF" for c in switch)
    ):
        return False
    switch_bits = (int(switch, 16) - 1) & 0xFF
    if switch_bits > 0xF:
        return False
    for prefix in ("SET_LEVEL=", "CMD="):
        if cmd[: len(prefix)].upper() == prefix:
            cmd = cmd[len(prefix) :]
    if len(cmd) > 7 or not cmd.isalnum():
        return False
    value = str2cmd(cmd) or (strtoul(cmd, 16) & 0xFF)
    cmd_bits = 0
    if value in (VALUE_ON, VALUE_ALLON):
        cmd_bits |= 1
    if value in (VALUE_ALLON, VALUE_ALLOFF):
        cmd_bits |= 2
    if value in (VALUE_ON, VALUE_OFF, VALUE_ALLON, VALUE_ALLOFF):
        value = 0xFF
    bitstream = ((id_bits << 6) | switch_bits | (cmd_bits << 4)) & U32
    _ac_send(wave, bitstream, value)
    return True


# --------------------------------------------------------------- plugin 005


def _tx_005(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "EURODOMEST;", 11):
        return False
    if buf[20] != ord(";") or buf[22] != ord(";"):
        return False
    buf[12], buf[13], buf[20] = "0", "x", 0
    bitstream = buf.str2int(12)
    buf[22] = 0
    button = buf.str2int(21) & 0xFF
    bitstream = (bitstream << 4) & U32
    bitstream += {1: 0x02, 2: 0x04, 3: 0x08, 6: 0x0D, 7: 0x0F}.get(button, 0)
    if button > 7:
        return False
    if buf.str2cmd(23) == VALUE_OFF:
        bitstream |= 1
    fpulse = 296
    for _ in range(8):
        buff = bitstream
        for _bit in range(24):
            bit = buff & 0x800000
            buff = (buff << 1) & U32
            if not bit:
                wave.high(fpulse * 3), wave.low(fpulse)
            else:
                wave.high(fpulse), wave.low(fpulse * 3)
        wave.high(fpulse), wave.low(fpulse * 32)
    return True


# --------------------------------------------------------------- plugin 006


def _send_bits(wave: _Wave, value: int, count: int, zero, one) -> None:
    """Most significant bit first, ``zero`` / ``one`` = list of (level, µs)."""
    for i in range(count - 1, -1, -1):
        for level, us in one if (value >> i) & 1 else zero:
            (wave.high if level else wave.low)(us)


def _tx_006(buf: _Buffer, wave: _Wave) -> bool:
    offset = 2 if buf.ncase(3, "AVIDSEN;", 8) else 0
    if not (buf.ncase(3, "BLYSS;", 6) or offset == 2):
        return False
    if buf[15 + offset] != ord(";") or buf[18 + offset] != ord(";"):
        return False
    buf[7 + offset], buf[8 + offset], buf[15 + offset] = "0", "x", 0
    bitstream = buf.str2int(7 + offset)
    home = 0
    c = chr(buf[16 + offset]).lower()
    if "a" <= c <= "p":
        home = ord(c) - ord("a")
    address = 0
    c = chr(buf[17 + offset]).lower()
    if "1" <= c <= "5":
        address = int(c)
    subchan = {1: 0x80, 2: 0x40, 3: 0x20, 4: 0x10, 5: 0x30}.get(address, 0)
    bitstream = ((bitstream << 8) + subchan + (home << 24)) & U32
    cmd = buf.str2cmd(19 + offset)
    if cmd == VALUE_OFF:
        bitstream |= 1
    elif cmd == VALUE_ALLOFF:
        bitstream |= 3
    elif cmd == VALUE_ALLON:
        bitstream |= 2
    fpulse = 400
    zero = ((0, fpulse * 2), (1, fpulse))
    one = ((0, fpulse), (1, fpulse * 2))
    rolling = (0x98, 0xDA, 0x1E, 0xE6, 0x67, 0x98)
    stamp = int(time.monotonic() * 1000) & 0xFF
    for repeat in range(9):
        wave.low(fpulse), wave.high(fpulse * 6)
        _send_bits(wave, 0x32 if offset == 0 else 0xFE, 8, zero, one)
        _send_bits(wave, bitstream, 28, zero, one)
        code = rolling[repeat] if repeat < len(rolling) else 0
        _send_bits(wave, (code << 8) + stamp, 16, zero, one)
        wave.low(24000)
    return True


# --------------------------------------------------------------- plugin 007

_CONRAD_OFF = (0xBE, 0x81, 0xAE, 0x9E, 0xB5, 0x8D, 0xA5, 0x95,
               0xB8, 0x84, 0xA8, 0x98, 0xB2, 0x8A, 0xA2, 0x92)  # fmt: skip
_CONRAD_ON = (0xB6, 0x8E, 0xA6, 0x96, 0xB9, 0x85, 0xA9, 0x99,
              0xB0, 0x88, 0xA0, 0x90, 0xBC, 0x82, 0xAC, 0x9C)  # fmt: skip


def _tx_007(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "CONRAD;", 7):
        return False
    if buf[16] != ord(";"):
        return False
    buf[8], buf[9], buf[16] = "0", "x", 0
    bitstream = buf.str2int(8)
    unit = buf.str2int(17) & 0xFF
    if unit < 16:
        cmd = buf.str2cmd(19)
        command = 0
        if cmd == VALUE_OFF:
            command = _CONRAD_OFF[unit]
        elif cmd == VALUE_ON:
            command = _CONRAD_ON[unit]
        elif cmd == VALUE_ALLON:
            command = 0x93
        elif cmd == VALUE_ALLOFF:
            command = 0xA3
        bitstream = (bitstream + (command << 24)) & U32
    fpulse, fpulse2 = 650, 450
    for _ in range(5):
        wave.high(fpulse), wave.low(fpulse * 10)
        _send_bits(
            wave,
            bitstream,
            32,
            ((1, fpulse2), (0, fpulse2 * 3)),
            ((1, fpulse2 * 3), (0, fpulse2)),
        )
        wave.high(fpulse2), wave.low(fpulse * 14)
    return True


# --------------------------------------------------------------- plugin 008


def _tx_008(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "KAMBROOK;", 9):
        return False
    if buf[18] != ord(";"):
        return False
    buf[10], buf[11], buf[18] = "0", "x", 0
    bitstream = buf.str2int(10)
    home = address = 0
    x = 19
    while True:
        c = chr(buf[x]).lower()
        x += 1
        if c in (";", "\0"):
            x -= c == "\0"
            break
        if "0" <= c <= "9":
            address = (address + ord(c) - ord("0")) & 0xFF
        if "a" <= c <= "d":
            home = ord(c) - ord("a")
    address = (address << 1) & 0xFF
    if buf.str2cmd(x) == VALUE_ON:
        address = (address - 1) & 0xFF
    address &= 0x0F
    bitstream = ((bitstream << 8) + ((home << 4) & 0xFF) + address) & U32
    fpulse, fpulse2 = 300, 700
    zero = ((1, fpulse), (0, fpulse))
    one = ((1, fpulse2), (0, fpulse))
    for _ in range(6):
        _send_bits(wave, 0x55, 8, zero, one)
        _send_bits(wave, bitstream, 32, zero, one)
        _send_bits(wave, 0xFF, 8, zero, one)
        wave.low(fpulse2 * 14)
    return True


# --------------------------------------------------------------- plugin 009

_X10_HOUSE = (0x60, 0x70, 0x40, 0x50, 0x80, 0x90, 0xA0, 0xB0,
              0xE0, 0xF0, 0xC0, 0xD0, 0x00, 0x10, 0x20, 0x30)  # fmt: skip
_X10_UNIT = {
    (1, 1): 0x00, (1, 0): 0x20, (2, 1): 0x10, (2, 0): 0x30,
    (3, 1): 0x08, (3, 0): 0x28, (4, 1): 0x18, (4, 0): 0x38,
    (5, 1): 0x40, (5, 0): 0x60, (6, 1): 0x50, (6, 0): 0x70,
    (7, 1): 0x48, (7, 0): 0x68, (8, 1): 0x58, (8, 0): 0x78,
}  # fmt: skip


def _tx_009(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "X10;", 4):
        return False
    buf[9], buf[10], buf[13] = "0", "x", 0
    home = _home_letter(buf.str2int(9), 0x51, 0x71)
    if home is None:
        return False
    address = 0
    x = 14
    c = 0
    while True:
        c = ord(chr(buf[x]).lower())
        x += 1
        if c in (ord(";"), 0):
            x -= c == 0
            break
        if ord("0") <= c <= ord("9"):
            address = (address * 10 + c - ord("0")) & 0xFF
    if home < 16:
        c = _X10_HOUSE[home]
    if address > 7:
        c = (c + 4) & 0xFF
        address -= 8
    command = 0
    value = buf.str2cmd(x)
    if value == 0:
        rest = buf.text(x).upper()
        if rest == "DIM":
            command = 3
        elif rest == "BRIGHT":
            command = 2
        c = (c + 4) & 0xFF
    elif value == VALUE_ON:
        command = 1
    elif value == VALUE_OFF:
        command = 0
    elif value == VALUE_ALLOFF:
        command, c = 4, (c + 4) & 0xFF
    elif value == VALUE_ALLON:
        command, c = 5, (c + 4) & 0xFF
    bits = _X10_UNIT.get((address, command), 0)
    bits = {2: 0x88, 3: 0x98, 4: 0x80, 5: 0x90}.get(command, bits)
    word = ((bits << 8) + (bits ^ 0xFF) + ((c ^ 0xFF) << 16) + (c << 24)) & U32
    fpulse = 375
    for _ in range(5):
        wave.high(fpulse * 12), wave.low(fpulse * 10)
        _send_bits(
            wave,
            word,
            32,
            ((1, fpulse), (0, fpulse)),
            ((1, fpulse), (0, fpulse * 4)),
        )
        wave.high(fpulse), wave.low(fpulse * 20)
    return True


# --------------------------------------------------------------- plugin 010


def _tx_010(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "TRC02RGB;", 9):
        return False
    address = strtoul(buf.text(12), 16)
    command = strtoul(buf.text(19), 16) & 0xFFFF
    fpulse = 500
    for _ in range(3):
        crc = 0
        buff = ((address << 8) + command) & U32
        wave.high(fpulse * 3), wave.low(fpulse)
        for _bit in range(32):
            bit = buff & 0x80000000
            buff = (buff << 1) & U32
            if not bit:
                wave.low(fpulse), wave.high(fpulse)
                crc = (crc + (crc ^ 0)) & 0xFF
            else:
                wave.high(fpulse), wave.low(fpulse)
                crc = (crc + (crc ^ 1)) & 0xFF
        if crc == 1:
            wave.wait(fpulse), wave.low(fpulse), wave.high(fpulse)
        else:
            wave.wait(fpulse), wave.high(fpulse), wave.low(fpulse)
    return True


# --------------------------------------------------------------- plugin 011


def _tx_011(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "HomeConfort;", 12):
        return False
    if buf[21] != ord(";"):
        return False
    buf[13], buf[14], buf[21] = "0", "x", 0
    bitstream1 = buf.str2int(13)
    home = address = 0
    x = 22
    while True:
        c = chr(buf[x]).lower()
        x += 1
        if c in (";", "\0"):
            x -= c == "\0"
            break
        if "0" <= c <= "9":
            address = (address + ord(c) - ord("0")) & 0xFF
        if "a" <= c <= "d":
            home = ord(c) - ord("a")
    bitstream1 = (bitstream1 << 5) & U32
    address = ((address - 1) & 0xFF) & 0x03
    bitstream1 += address
    bitstream1 += ({0: 0, 1: 2, 2: 1, 3: 3}[home] << 3) & 0xFF
    bitstream2 = 1
    cmd = buf.str2cmd(x)
    if cmd == VALUE_ON:
        bitstream2 = 0x81
    elif cmd == VALUE_ALLOFF:
        bitstream2, bitstream1 = 0x41, bitstream1 + 4
    elif cmd == VALUE_ALLON:
        bitstream2, bitstream1 = 0xC1, bitstream1 + 4
    low, high = 270, 720
    pulses = {1: 2600}
    for i in range(2, 103, 2):
        if i < 50:
            bit = bitstream1 & 0x800000
            bitstream1 = (bitstream1 << 1) & U32
        else:
            bit = bitstream2 & 0x800000
            bitstream2 = (bitstream2 << 1) & U32
        pulses[i], pulses[i + 1] = (high, low) if bit else (low, high)
    pulses[98], pulses[99] = 300, 175
    _raw_send(wave, pulses, 100, 8, 125)
    return True


# --------------------------------------------------------------- plugin 012

_FLAMINGO = {
    0: (0x24D319A0, 0x246008E0, 0x26BB9860, 0x26D4BFA0),
    1: (0x2561B560, 0x24A3F5E0, 0x27B27B60, 0x24543A20),
}


def _tx_012(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "FA500;", 6):
        return False
    if buf[16] != ord(";"):
        return False
    off = 1 if buf.str2cmd(20) == VALUE_OFF else 0
    codes = _FLAMINGO[off]
    fpulse = 350
    for repeat in range(9):
        wave.high(fpulse), wave.low(fpulse * 15)
        _send_bits(
            wave,
            codes[repeat % 4] >> 4,
            28,
            ((1, fpulse), (0, fpulse * 3)),
            ((1, fpulse * 3), (0, fpulse)),
        )
    return True


# --------------------------------------------------------------- plugin 013


def _tx_013(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "POWERFIX;", 9):
        return False
    if buf[18] != ord(";"):
        return False
    buf[10], buf[11], buf[18] = "0", "x", 0
    bitstream = (buf.str2int(10) << 8) & U32
    unit = buf.str2int(19) & 0xFF
    command = {1: 0x82, 2: 0x40, 3: 0xC2}.get(unit, 0)
    cmd = buf.str2cmd(21)
    if cmd == VALUE_ON:
        command |= 0x10
    elif cmd == VALUE_ALLOFF:
        command = 0xE0
    elif cmd == VALUE_ALLON:
        command = 0xF0
    bitstream = (bitstream + command) & U32
    low, high = 650, 1300
    pulses = {1: low}
    parity = 1
    for i in range(2, 40, 2):
        bit = bitstream & 0x80000
        bitstream = (bitstream << 1) & U32
        if not bit:
            pulses[i], pulses[i + 1] = low, high
        else:
            parity ^= 1
            pulses[i], pulses[i + 1] = high, low
    pulses[40], pulses[41] = (low, high) if parity == 0 else (high, low)
    _raw_send(wave, pulses, 42, 7, 20)
    return True


# --------------------------------------------------------------- plugin 015


def _tx_015(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "HOMEEASY;", 9):
        return False
    if buf[20] != ord(";"):
        return False
    buf[10], buf[11], buf[20] = "0", "x", 0
    address = buf.str2int(10)
    buf[19], buf[20] = "0", "x"
    commandcode = buf.str2int(19)
    cmd = buf.str2cmd(24 if buf[23] == ord(";") else 23)
    group = 0
    if cmd == VALUE_OFF:
        cmd = 0
    if cmd == VALUE_ON:
        cmd = 1
    if cmd == VALUE_ALLON:
        cmd, group = 1, 1
    if cmd == VALUE_ALLOFF:
        cmd, group = 0, 1
    commandcode &= 0x3F
    if group:
        commandcode |= 0x30C0
        commandcode = (
            (commandcode & 0xFDFF) | 0x200 if cmd == 1 else commandcode | 0x100
        )
    else:
        commandcode |= 0x2040
        commandcode = (
            (commandcode & 0xFDFF) | 0xE00 if cmd == 1 else commandcode | 0xD00
        )
    fpulse = 275
    zero = ((1, fpulse), (0, fpulse))
    one = ((1, fpulse), (0, fpulse * 5))
    for _ in range(6):
        _send_bits(wave, 0x63C, 11, zero, one)
        _send_bits(wave, address, 32, zero, one)
        _send_bits(wave, commandcode, 14, zero, one)
        wave.high(fpulse), wave.low(fpulse * 26)
    return True


# --------------------------------------------------------------- plugin 070


def _tx_070(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "SELECTPLUS;", 11):
        return False
    buf[12], buf[13], buf[20] = "0", "x", 0
    address = (buf.str2int(12) << 4) & U32
    fpulse, fretrans = 364, 16
    for repeat in range(fretrans + 1):
        wave.high(fpulse * 3)
        _send_bits(
            wave,
            address,
            17,
            ((0, fpulse), (1, fpulse * 3)),
            ((0, fpulse * 3), (1, fpulse)),
        )
        wave.write(0)
        if repeat < fretrans:
            wave.wait(fpulse * 16)
    return True


# --------------------------------------------------------------- plugin 072


def _tx_072(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "BYRON;", 5):
        return False
    if buf[15] != ord(";"):
        return False
    buf[9], buf[10], buf[15] = "0", "x", 0
    bits1 = buf.str2int(9) & 0xFFFF
    buf[14], buf[15], buf[18] = "0", "x", 0
    bits2 = buf.str2int(14) & 0xFFFF
    low, high, space = 350, 675, 250
    pulses = {1: low}
    for x in range(17, 1, -1):
        pulses[x] = high if bits1 & 1 else low
        bits1 >>= 1
    for x in range(25, 17, -1):
        pulses[x] = high if bits2 & 1 else low
        bits2 >>= 1
    pulses[26] = space
    _raw_send(wave, pulses, 26, 20, 3, multiply=50)
    return True


# --------------------------------------------------------------- plugin 073


def _tx_073(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "DELTRONIC;", 10):
        return False
    buf[11], buf[12], buf[19] = "0", "x", 0
    address = buf.str2int(11) | 0x00000FF0
    period = 640
    wave.high(period), wave.low(36 * period), wave.high(period)
    for _ in range(16):
        _send_bits(
            wave,
            address & 0xFFF,
            12,
            ((0, period), (1, 2 * period)),
            ((0, 2 * period), (1, period)),
        )
        wave.low(36 * period), wave.high(period)
    wave.write(0)
    return True


# --------------------------------------------------------------- plugin 074


def _tx_074(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "BYRON MP;", 9):
        return False
    buf[10], buf[11], buf[18] = "0", "x", 0
    address = ((buf.str2int(10) << 11) | 0x7AD) & U32
    fpulse = 175
    for _ in range(8):
        buff = address
        for _bit in range(11):
            bit = buff & 1
            buff >>= 1
            if not bit:
                wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse)
                wave.low(fpulse * 3)
            else:
                wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse * 3)
                wave.low(fpulse)
        if not buff & 1:
            wave.high(fpulse * 3), wave.low(fpulse), wave.high(fpulse * 3)
            wave.low(fpulse)
        else:
            wave.high(fpulse), wave.low(fpulse * 3), wave.high(fpulse * 3)
            wave.low(fpulse)
        wave.high(fpulse), wave.low(fpulse * 31)
    return True


# --------------------------------------------------------------- plugin 080


def _tx_080(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "FA20RF;", 7):
        return False
    if buf[18] != ord(";"):
        return False
    buf[8], buf[9], buf[16] = "0", "x", 0
    bitstream = buf.str2int(8)
    if buf.str2cmd(19) != VALUE_ON:
        return True  # accepted, nothing sent (as the gateway does)
    start, space, low, high = 3000, 675, 1250, 2550
    pulses = {1: start, 2: space + 125, 3: space + 25}
    for x in range(49, 2, -2):
        pulses[x] = space
        pulses[x + 1] = high if bitstream & 1 else low
        bitstream >>= 1
    pulses[51], pulses[52] = space, 0
    _raw_send(wave, pulses, 52, 10, 20, multiply=50)
    return True


# --------------------------------------------------------------- plugin 083

_DOOYA = {"on": 0x11, "up": 0x11, "off": 0x33, "stop": 0x55, "down": 0x33}


def _tx_083(buf: _Buffer, wave: _Wave) -> bool:
    if not buf.ncase(3, "BrelMotor;", 10):
        return False
    tokens = [t for t in buf.text(0).split(";") if t]
    if len(tokens) < 5:
        return False
    address, subaddress, text = tokens[2], tokens[3], tokens[4].lower()
    command = 0
    for prefix, value in (
        ("on", 0x11), ("up", 0x11), ("off", 0x33), ("stop", 0x55),
        ("down", 0x33), ("go_up", 0x11), ("go_down", 0x33),
    ):  # fmt: skip
        if text.startswith(prefix):
            command = value
            break
    if not command:
        return False

    def scale(us: int) -> int:  # stored / 32, sent * 42
        return (us // 32) * 42

    pulses = [scale(4512), scale(1472)]
    for chunk in (address, subaddress, f"{command:2x}"):
        for char in chunk:
            value = int(char, 16) if char in "0123456789abcdefABCDEF" else 0xFF
            for _ in range(4):
                if value & 0x8:
                    pulses += [scale(608), scale(192)]
                else:
                    pulses += [scale(192), scale(608)]
                value = (value << 1) & 0xFF
    pulses += [0, scale(4992)]
    for _ in range(5):
        for i in range(0, len(pulses), 2):
            wave.high(pulses[i]), wave.low(pulses[i + 1])
    return True


# --------------------------------------------------------------------------

# Same order as the gateway tries its transmit plugins.
_PLUGINS: tuple[Callable[[_Buffer, _Wave], bool], ...] = (
    _tx_003, _tx_004, _tx_005, _tx_006, _tx_007, _tx_008, _tx_009, _tx_010,
    _tx_011, _tx_012, _tx_013, _tx_015, _tx_070, _tx_072, _tx_073, _tx_074,
    _tx_080, _tx_083,
)  # fmt: skip

PROTOCOLS = (
    "Kaku", "AB400D", "Impuls", "PT2262", "TriState", "NewKaku", "Eurodomest",
    "Blyss", "Avidsen", "Conrad", "Kambrook", "X10", "TRC02RGB", "HomeConfort",
    "FA500", "Powerfix", "HomeEasy", "SelectPlus", "Byron", "Deltronic",
    "Byron MP", "FA20RF", "BrelMotor",
)  # fmt: skip


def rflink_pulses(command: str) -> list[int] | None:
    """Pulses the gateway would transmit for ``command``, None if unknown.

    An empty list means the gateway accepts the command but sends nothing.
    """
    if not command.strip().startswith("10;"):
        return None
    for plugin in _PLUGINS:
        wave = _Wave()
        if plugin(_Buffer(command), wave):
            return wave.result()
    return None
