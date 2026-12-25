#!/usr/bin/env python3
"""Userspace driver for the Kooner/ITL USB SIM reader (05e3:fd21) via pyusb.

Usage:
  simreader.py info                          reader status, card init, card reset
  simreader.py phonebook [limit]             read phonebook records (default 250)
  simreader.py write <idx> <name> <number>   write one phonebook record
  simreader.py write-batch <file|->          write CSV lines: index,name,number
  simreader.py delete <idx|start-end> [...]  delete one or more records
  simreader.py sms [limit]                   read SMS records (default 50)
  simreader.py sms-write <idx> <num> <text>  write one SMS record
  simreader.py sms-delete <idx|start-end>... delete one or more SMS records
  simreader.py raw <hex>                     send raw command bytes, dump reply

Options:
  --no-reset    skip initial USB reset
  --len <N>     skip card-read auto-detection and use N-byte ADN payload

Note: PIN-protected SIM cards are not supported.

Examples:
  simreader.py write 1 "Alice" "+15550100"
  printf "1,Alice,+15550100\\n2,Bob,+15550101\\n" | simreader.py write-batch -
  simreader.py sms-write 1 "+15550100" "Hello SIM SMS!"
"""
import csv
import sys
import time

import usb.core

VID, PID = 0x05E3, 0xFD21
EP_IN = 0x81
REG = 0x241
BM_REQUEST_TYPE = 0x40
B_REQUEST = 0x01

RECORD_HDR = b"\x5a"
DEFAULT_PAYLOAD_LEN = 30  # 16-byte alpha + 14-byte number/spare


class SimReader:
    def __init__(self):
        self.dev = usb.core.find(idVendor=VID, idProduct=PID)
        if self.dev is None:
            raise RuntimeError("SIM reader 05e3:fd21 not found")
        self.dev.set_configuration()
        self._buf = b""

    # ---- low level ----

    def reset(self):
        """USB reset; recovers the reader from a stuck state."""
        self.dev.reset()
        time.sleep(0.6)
        self.dev.set_configuration()
        time.sleep(0.3)
        self._buf = b""

    def cmd(self, data):
        """Send a command over the vendor control pipe."""
        return self.dev.ctrl_transfer(BM_REQUEST_TYPE, B_REQUEST, REG, 0, data, timeout=1000)

    def read(self, timeout=400):
        """One bulk-IN read appended to the stream buffer; True if new data."""
        try:
            chunk = bytes(self.dev.read(EP_IN, 64, timeout=timeout))
        except usb.core.USBError as e:
            if e.errno == 110:  # ETIMEDOUT
                return False
            raise
        self._buf += chunk
        return True

    def expect(self, data, tries=5, timeout=400):
        """Send command and read until data arrives; returns bytes (b'' on timeout)."""
        self.cmd(data)
        got = b""
        for _ in range(tries):
            if self.read(timeout):
                got = self._buf
                self._buf = b""
                break
        return got

    # ---- packet stream parsing ----

    def _pop_packet(self):
        """Pop the next packet from the stream buffer.

        Returns bytes for a packet, b'skip' if one garbage byte was dropped,
        or None if more data is needed.
        """
        b = self._buf
        if not b:
            return None
        if b[0] == 0xCA:
            n = 4
        elif b[0] == 0xCB:
            n = 6
        elif b[0] == 0x5A:
            if len(b) < 2:
                return None
            n = b[1] + 1
        elif b[0] in (0x82, 0xD4, 0x9B):
            n = 1
        else:
            self._buf = b[1:]
            return b"skip"
        if len(b) < n:
            return None
        pkt = b[:n]
        self._buf = b[n:]
        return pkt

    def wait_packet(self, pred, tries=6, timeout=400):
        """Send nothing; read from the device until a packet matches pred()."""
        for _ in range(tries):
            while True:
                p = self._pop_packet()
                if p is None:
                    break
                if p != b"skip" and pred(p):
                    return p
            self.read(timeout)
        while True:
            p = self._pop_packet()
            if p is None:
                return b""
            if p != b"skip" and pred(p):
                return p

    # ---- card operations ----

    def status(self):
        self.cmd(b"\xf2")
        return self.wait_packet(lambda p: p[:2] == b"\xcb\x05")

    def card_up(self):
        """FE/F0 init; returns status packet (CB 05 1D ... when card is up)."""
        self.cmd(b"\xfe")
        self.read()
        self.cmd(b"\xf0")
        return self.wait_packet(lambda p: p[:2] == b"\xcb\x05" and len(p) > 2 and p[2] & 0x10)

    def card_reset(self):
        self.cmd(b"\xd4")
        return self.wait_packet(lambda p: p == b"\x82")

    def _open_read(self, mode_cmd, require_up=True, retries=3):
        """Enter read mode (F2 -> FE -> mode_cmd -> D4); raises on failure."""
        last = ""
        for _ in range(retries):
            if not self.status():
                last = "no status"
            else:
                self.cmd(b"\xfe")
                self.read(timeout=400)
                self.cmd(mode_cmd)
                st = self.wait_packet(
                    lambda p: p[:2] == b"\xcb\x05"
                    and (not require_up or (len(p) > 2 and bool(p[2] & 0x10))),
                    tries=10,
                )
                if not st:
                    last = "card init failed"
                else:
                    rs = self.card_reset()
                    if rs:
                        return True
                    last = "card reset failed"
            self.reset()
        raise RuntimeError("could not open card: %s" % last)

    def open_card(self, retries=3):
        """Enter phonebook read mode (FE -> F0 -> D4)."""
        return self._open_read(b"\xf0", require_up=True, retries=retries)

    def open_sms(self, retries=3):
        """Enter SMS read mode (FE -> F2 -> D4)."""
        return self._open_read(b"\xf2", require_up=False, retries=retries)

    def read_record(self, index, tries=6):
        """Read one record (phonebook or SMS depending on mode)."""
        def match(p):
            if p[:1] == b"\xca":
                return True
            return p[:1] == RECORD_HDR and len(p) >= 4 and p[2] == index and sum(p) & 0xFF == 0
        self.cmd(b"M" + bytes([index]))
        pkt = self.wait_packet(match, tries=tries)
        if not pkt or pkt[:1] == b"\xca":
            return None
        return pkt[3:-1]

    def _open_write(self, mode_cmd, require_up=True, retries=3):
        """Enter write mode (F2 -> FE -> mode_cmd -> 82); raises on failure."""
        last = ""
        for _ in range(retries):
            if not self.status():
                last = "no status"
            else:
                self.cmd(b"\xfe")
                self.read(timeout=400)
                self.cmd(mode_cmd)
                st = self.wait_packet(
                    lambda p: p[:2] == b"\xcb\x05"
                    and (not require_up or (len(p) > 2 and bool(p[2] & 0x10))),
                    tries=10,
                )
                if not st:
                    last = "write init failed"
                else:
                    self.cmd(b"\x82")
                    ack = self.wait_packet(lambda p: p == b"\xd4")
                    if ack:
                        return True
                    last = "write sync (82) failed"
            self.reset()
        raise RuntimeError("could not open write mode: %s" % last)

    def open_write(self, retries=3):
        """Enter phonebook write mode (F2 -> FE -> F1 -> 82)."""
        return self._open_write(b"\xf1", require_up=True, retries=retries)

    def open_sms_write(self, retries=3):
        """Enter SMS write mode (F2 -> FE -> F3 -> 82)."""
        return self._open_write(b"\xf3", require_up=False, retries=retries)

    def write_record(self, index, payload, tries=8):
        """Write one phonebook record (use all-0xFF payload to delete)."""
        if not 1 <= index <= 0xFA:
            raise ValueError("record index must be 1..250")
        if len(payload) < 14 or len(payload) > 250:
            raise ValueError("invalid payload length: %d" % len(payload))
        pkt = bytes([0x5A, len(payload) + 3, index]) + payload
        pkt += bytes([(-sum(pkt)) & 0xFF])
        self.cmd(pkt)
        resp = self.wait_packet(lambda p: p == b"\xd4" or p[:1] == b"\xca", tries=tries)
        return resp == b"\xd4"

    def close_write(self):
        """End phonebook write mode (9B)."""
        self.cmd(b"\x9b")
        self.read(timeout=200)


def _decode_bcd_number(data, max_nibbles, ton):
    """Decode a semi-octet BCD (or GSM-7 alphanumeric) phone number."""
    if (ton & 0x70) == 0x50:  # GSM 7-bit alphanumeric
        return _unpack_gsm7(data, (max_nibbles * 4) // 7)
    digits = "".join("%X%X" % (b & 0x0F, b >> 4) for b in data)[:max_nibbles].rstrip("F")
    return ("+" + digits) if (ton & 0x70) == 0x10 and digits else digits


_NIBBLE_MAP = {str(d): d for d in range(10)}
_NIBBLE_MAP.update({"*": 0xA, "#": 0xB, "p": 0xC, "P": 0xC})


def _encode_bcd_number(number, max_digits=None):
    """Encode a phone number into (num_digits, ton_npi, bcd_bytes)."""
    ton = 0x91 if number.startswith("+") else 0x81
    raw = number[1:] if number.startswith("+") else number
    nibbles = []
    for ch in raw:
        if ch not in _NIBBLE_MAP:
            raise ValueError("invalid dialing character: %r" % ch)
        nibbles.append(_NIBBLE_MAP[ch])
    if max_digits is not None and len(nibbles) > max_digits:
        raise ValueError("number too long (max %d digits)" % max_digits)
    bcd = bytearray()
    for i in range(0, len(nibbles), 2):
        lo = nibbles[i]
        hi = nibbles[i + 1] if i + 1 < len(nibbles) else 0xF
        bcd.append((hi << 4) | lo)
    return len(nibbles), ton, bytes(bcd)


def encode_adn(name, number, payload_len=DEFAULT_PAYLOAD_LEN):
    """Encode a name and phone number into an EF_ADN payload."""
    alpha_len = payload_len - 14
    alpha = name.encode("latin-1", "replace")[:alpha_len].ljust(alpha_len, b"\xff")
    if not number:
        return alpha + b"\xff" * 14
    _digits, ton, bcd = _encode_bcd_number(number, max_digits=20)
    length = len(bcd) + 1  # includes TON/NPI byte
    num_field = bytes([length, ton]) + bcd.ljust(10, b"\xff")
    return alpha + num_field + b"\xff\xff"


def decode_adn(payload):
    """Decode an EF_ADN payload (alpha id + TON/NPI + BCD number)."""
    alpha_len = len(payload) - 14
    name = payload[:alpha_len].split(b"\xff")[0].decode("latin-1", "replace")
    num = ""
    if alpha_len >= 0 and len(payload) >= alpha_len + 12:
        length, ton = payload[alpha_len], payload[alpha_len + 1]
        if 1 < length <= 11:
            num = _decode_bcd_number(
                payload[alpha_len + 2 : alpha_len + 12], (length - 1) * 2, ton
            )
    return name, num


SMS_STATUS = {
    0x00: "free",
    0x01: "read",
    0x03: "unread",
    0x05: "sent",
    0x07: "unsent",
}
SMS_LEN = 176
GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./"
    "0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿"
    "abcdefghijklmnopqrstuvwxyzäöñüà"
)


def _unpack_gsm7(data, septets, skip_septets=0):
    bits = 0
    nbits = 0
    out = []
    idx = 0
    for b in data:
        bits |= b << nbits
        nbits += 8
        while nbits >= 7 and len(out) + idx < septets:
            val = bits & 0x7F
            bits >>= 7
            nbits -= 7
            if idx < skip_septets:
                idx += 1
            else:
                out.append(GSM7_BASIC[val] if val < len(GSM7_BASIC) else "?")
    return "".join(out)


def _pack_gsm7(text):
    septets = [GSM7_BASIC.index(ch) for ch in text]
    out = bytearray()
    bits = 0
    nbits = 0
    for s in septets:
        bits |= s << nbits
        nbits += 7
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8
    if nbits:
        out.append(bits & 0xFF)
    return len(septets), bytes(out)


def decode_sms(payload):
    """Decode a 176-byte EF_SMS record into (status, addr, timestamp, text)."""
    status = SMS_STATUS.get(payload[0], "0x%02x" % payload[0])
    if payload[0] == 0x00 or len(payload) < 4:
        return status, "", "", ""
    pos = 1
    smsc_len = payload[pos]
    pos += 1 + (smsc_len if smsc_len < 20 else 0)
    if pos >= len(payload):
        return status, "", "", ""
    first = payload[pos]
    pos += 1
    mti = first & 0x03
    udhi = bool(first & 0x40)
    if mti == 0x01 and pos < len(payload):  # SMS-SUBMIT
        pos += 1  # TP-MR
    if pos + 2 > len(payload):
        return status, "", "", ""
    da_digits = payload[pos]
    da_ton = payload[pos + 1]
    da_bytes = (da_digits + 1) // 2
    pos += 2
    addr = _decode_bcd_number(payload[pos : pos + da_bytes], da_digits, da_ton)
    pos += da_bytes
    if pos + 2 > len(payload):
        return status, addr, "", ""
    _pid, dcs = payload[pos], payload[pos + 1]
    pos += 2
    ts = ""
    if mti == 0x00 and pos + 7 <= len(payload):  # SMS-DELIVER SCTS
        s = [((b & 0x0F) * 10 + (b >> 4)) for b in payload[pos : pos + 6]]
        ts = "20%02d-%02d-%02d %02d:%02d:%02d" % tuple(s)
        pos += 7
    elif mti == 0x01:  # SMS-SUBMIT VP
        vpf = (first >> 3) & 0x03
        pos += {0: 0, 2: 1, 1: 7, 3: 7}[vpf]
    if pos >= len(payload):
        return status, addr, ts, ""
    udl = payload[pos]
    pos += 1
    ud = payload[pos:]
    udh_bytes = (ud[0] + 1) if (udhi and ud) else 0
    if (dcs & 0x0C) == 0x08:  # UCS2
        text = ud[udh_bytes:udl].decode("utf-16-be", "replace")
    elif (dcs & 0x0C) == 0x04:  # 8-bit
        text = ud[udh_bytes:udl].decode("latin-1", "replace")
    else:  # GSM 7-bit
        skip = (udh_bytes * 8 + 6) // 7 if udh_bytes else 0
        text = _unpack_gsm7(ud, udl, skip_septets=skip)
    return status, addr, ts, text


def encode_sms(number, text, status=0x03):
    """Encode an SMS into a 176-byte EF_SMS record (SMS-DELIVER or SMS-SUBMIT)."""
    num_digits, ton, bcd = _encode_bcd_number(number)
    try:
        udl, ud = _pack_gsm7(text)
        dcs = 0x00
    except ValueError:
        ud = text.encode("utf-16-be")
        udl = len(ud)
        dcs = 0x08
    if status in (0x05, 0x07):  # SMS-SUBMIT
        hdr = bytes([0x01, 0x00, num_digits, ton]) + bcd + bytes([0x00, dcs, udl])
    else:  # SMS-DELIVER
        scts = bytes([0x62, 0x21, 0x52, 0x22, 0x00, 0x00, 0x00])
        hdr = bytes([0x04, num_digits, ton]) + bcd + bytes([0x00, dcs]) + scts + bytes([udl])
    rec = bytes([status, 0x00]) + hdr + ud
    if len(rec) > SMS_LEN:
        raise ValueError("SMS too long (%d > %d bytes)" % (len(rec), SMS_LEN))
    return rec.ljust(SMS_LEN, b"\xff")


def parse_indices(args):
    """Parse index arguments like '1', '5', or '1-10' into a list of ints."""
    indices = []
    for arg in args:
        if "-" in arg:
            lo_s, hi_s = arg.split("-", 1)
            lo, hi = int(lo_s, 0), int(hi_s, 0)
            if lo > hi:
                raise ValueError("invalid range: %s" % arg)
            indices.extend(range(lo, hi + 1))
        else:
            indices.append(int(arg, 0))
    return indices


def detect_payload_len(r, reset_after=True):
    """Read record 1 to determine the card's EF_ADN payload length."""
    r.open_card()
    sample = r.read_record(1)
    if reset_after:
        r.reset()
    return len(sample) if sample else DEFAULT_PAYLOAD_LEN


def _write_batch(r, open_fn, records, verb):
    """Open write mode once, write (index, payload) pairs, then close."""
    open_fn()
    all_ok = True
    try:
        for index, payload in records:
            ok = r.write_record(index, payload)
            print("%s %d: %s" % (verb, index, "ok" if ok else "no ack"))
            all_ok = all_ok and ok
    finally:
        r.close_write()
    return 0 if all_ok else 1


def _read_csv_rows(path):
    """Read (index, name, number) tuples from a CSV file or stdin ('-')."""
    src = sys.stdin if path == "-" else open(path, newline="", encoding="utf-8")
    try:
        rows = []
        for row in csv.reader(src):
            if not row or row[0].lstrip().startswith("#"):
                continue
            if len(row) < 3:
                raise ValueError("expected index,name,number: %r" % (row,))
            rows.append((int(row[0].strip(), 0), row[1], row[2].strip()))
        return rows
    finally:
        if src is not sys.stdin:
            src.close()


def _parse_cli(argv):
    """Extract flags (--no-reset, --len N) and positional arguments."""
    args = []
    no_reset = False
    payload_len = None
    i = 1
    while i < len(argv):
        if argv[i] == "--no-reset":
            no_reset = True
        elif argv[i] == "--len" and i + 1 < len(argv):
            payload_len = int(argv[i + 1], 0)
            i += 1
        else:
            args.append(argv[i])
        i += 1
    return args, no_reset, payload_len


def main(argv):
    args, no_reset, payload_len = _parse_cli(argv)
    what = args[0] if args else "info"
    if what in ("-h", "--help", "help"):
        print(__doc__)
        return 0

    r = SimReader()
    if not no_reset:
        r.reset()

    if what == "info":
        print("status :", r.status().hex(" "))
        print("card   :", r.card_up().hex(" "))
        print("reset  :", r.card_reset().hex(" "))
        return 0

    if what in ("phonebook", "sms"):
        is_sms = what == "sms"
        limit = int(args[1], 0) if len(args) > 1 else (50 if is_sms else 0xFA)
        r.open_sms() if is_sms else r.open_card()
        for idx in range(1, limit + 1):
            payload = r.read_record(idx)
            if payload is None:
                if idx == 1:
                    print("%3d : <no answer>" % idx)
                break
            if (is_sms and payload[0] == 0x00) or payload == b"\xff" * len(payload):
                continue
            if is_sms:
                st, addr, ts, text = decode_sms(payload)
                print("%3d : [%-6s] %-16s %-19s %s" % (idx, st, addr, ts, text))
            else:
                name, num = decode_adn(payload)
                print("%3d : %-20s %-15s [%s]" % (idx, name, num, payload.hex(" ")))
        return 0

    if what == "write":
        if len(args) < 4:
            print("usage: simreader.py write <index> <name> <number>")
            return 1
        plen = payload_len or detect_payload_len(r)
        payload = encode_adn(args[2], args[3], payload_len=plen)
        return _write_batch(r, r.open_write, [(int(args[1], 0), payload)], "write")

    if what == "write-batch":
        if len(args) < 2:
            print("usage: simreader.py write-batch <file|->")
            return 1
        rows = _read_csv_rows(args[1])
        if not rows:
            return 0
        plen = payload_len or detect_payload_len(r)
        records = [(idx, encode_adn(name, num, payload_len=plen)) for idx, name, num in rows]
        return _write_batch(r, r.open_write, records, "write")

    if what == "delete":
        if len(args) < 2:
            print("usage: simreader.py delete <idx|start-end> [...]")
            return 1
        plen = payload_len or detect_payload_len(r)
        empty = b"\xff" * plen
        return _write_batch(r, r.open_write, [(i, empty) for i in parse_indices(args[1:])], "delete")

    if what == "sms-write":
        if len(args) < 4:
            print("usage: simreader.py sms-write <index> <number> <text>")
            return 1
        payload = encode_sms(args[2], args[3])
        return _write_batch(r, r.open_sms_write, [(int(args[1], 0), payload)], "sms-write")

    if what == "sms-delete":
        if len(args) < 2:
            print("usage: simreader.py sms-delete <idx|start-end> [...]")
            return 1
        empty = b"\x00" + b"\xff" * (SMS_LEN - 1)
        return _write_batch(
            r, r.open_sms_write, [(i, empty) for i in parse_indices(args[1:])], "sms-delete"
        )

    if what == "raw":
        data = bytes.fromhex(args[1].replace(" ", ""))
        resp = r.expect(data)
        print("sent:", data.hex(" "))
        print("recv:", resp.hex(" "))
        return 0

    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
