# Protocol: Kooner/ITL USB SIM reader (05e3:fd21)

Recovered from SimEditor 2.6.8 (IT01) by running the app against a stubbed
transport layer and against the real reader.

## USB interface

| Property        | Value                                              |
|-----------------|----------------------------------------------------|
| VID:PID         | 05e3:fd21 (descriptor claims "3M TL20 Temperature Logger") |
| USB version     | 1.1                                                |
| Interface       | 1 interface, vendor specific (FF/FF/FF)            |
| Endpoints       | EP 0x81 bulk IN (wMaxPacketSize 8) only             |
| Windows driver  | `knrusb.inf` -> usbscan.sys (Still Image class)     |

Because there is no bulk OUT endpoint, commands go over the **control pipe**;
data comes back on the bulk IN endpoint.

## Wire protocol

Command (host -> device), vendor control transfer:

```
bmRequestType = 0x40
bRequest      = 0x01
wValue        = register offset (0x0241 for the command register)
wIndex        = 0
data          = command bytes
```

Response (device -> host): bulk IN on EP 0x81, variable length.

Under usbscan.sys this is expressed as `IOCTL_WRITE_REGISTERS` /
`IOCTL_READ_REGISTERS` with an `IO_BLOCK`:

```
typedef struct _IO_BLOCK {
    unsigned uOffset;   // -> wValue  (0x241 for the command register)
    unsigned uLength;   // -> transfer length
    PUCHAR   pbyData;   // -> data buffer
    unsigned uIndex;    // -> wIndex (0)
} IO_BLOCK;
```

## Command set

Verified on hardware (used by SimEditor's phonebook flow):

| Command        | Meaning              | Response                                  |
|----------------|----------------------|-------------------------------------------|
| `F2`           | reader status / SMS read | `CB 05 0D C0 B0 B3` (after `FE`: enters SMS read) |
| `FE`, `F0`     | card init (phonebook read) | `CB 05 1D ...` (byte 2 bit 0x10 = card up) |
| `FE`, `F2`     | card init (SMS read) | `CB 05 ...` |
| `D4`           | card reset           | `82`                                      |
| `M <index>`    | read record          | `5A <len> <index> <payload> <checksum>`   |

Write/delete flow (recovered from SimEditor `CSimCtrl` / `CSIMCARD_DATA_DN` / `CSIMCARD_DATA_SM`, verified live on hardware):

| Command                              | Meaning              | Response          |
|--------------------------------------|----------------------|-------------------|
| `FE`, `F1` (`FE`, `F3` for SMS)      | enter write mode     | `CB 05 1x ...`    |
| `82`                                 | write sync           | `D4`              |
| `5A <len> <index> <payload> <cksum>` | write/delete record  | `D4`              |
| `9B`                                 | end write mode       | (none)            |

PIN commands (recovered from SimEditor, not yet verified on a PIN-locked SIM):

| Command                              | Meaning              | Response          |
|--------------------------------------|----------------------|-------------------|
| `FC`                                 | PIN status check     | `64 F0 <state>` (`00`=unlocked, `10`=locked) |
| `C2 <8-byte PIN, FF-padded>`         | PIN verify/challenge | `CB 05 ...` (after `C1`) |
| `FB`, then `<old 8B><new 8B><cksum>` | PIN change           | `D4` after `FB`, `B9` after 17B packet |

- To delete a phonebook (`EF_ADN`) record, the payload is all `0xFF`.
- SMS (`EF_SMS`) records use `5A B3 <index> <176-byte EF_SMS> <checksum>` (180 bytes total: 1-byte status `0x00`=free, `0x01`=read, `0x03`=unread, `0x05`=sent, `0x07`=unsent, followed by 175-byte SMSC + TPDU padded with `0xFF`). To delete an SMS record, set status byte to `0x00` and the remaining 175 bytes to `0xFF`.

Additional command senders found in SimEditor, probed live against the
reader in read mode (card powered up, sacrificial SIM):

| Command          | Result on 05e3:fd21                                        |
|------------------|------------------------------------------------------------|
| `F1`             | card power ON, replies `CB 05 1D 4C 1E A9`                  |
| `F3`             | card power OFF, status returns to `CB 05 0D ...`            |
| `82`, `9B`, `FB`, `FC` | reader replies `CA 03 xx xx` (event), record reads stop |
| `C2 <8 bytes>`   | same for zeros, FF, or a SELECT MF APDU fragment            |
| 17-byte packet   | no reply, record reads stop                                 |

So the reader accepts only the high-level bridge commands; there is no raw
APDU passthrough to the host (a `C2` carrying `A0 A4 00 00 02 3F 00` did not
produce an ISO 7816 response). `CA 03 xx xx` appears to be a status/error
event; a USB reset recovers the reader afterwards.

The application also contains a complete ISO 7816 T=0 engine and transport classes for
several readers (`CUSBDLL_ITL1001/1002/1003`, `CISSIUart_Dll`), plus SIM file
system classes (`C_SIMCARD_DATA_*` for ADN/SMS). Standard SIM APDUs are handled
by the reader firmware; the host only sees the bridge commands above.

## Packet formats

Record packet (34 bytes):

```
5A 21 <index> <30-byte ADN record> <checksum>
checksum = (-(sum of all preceding bytes)) & 0xFF   # whole packet sums to 0
```

The 30-byte payload mirrors an EF_ADN record:

```
[ 0..15] alpha identifier (FF padded)
[16]     length of dialing number (BCD digits)
[17]     TON/NPI (0x91 = international, 0x81 = unknown)
[18..27] dialing number, BCD (low nibble first), 10 bytes
[28..29] spare
```

Status/event packets: `CB 05 ...` (6 bytes), `CA 03 ...` (4 bytes), `82` (1 byte).
`CA`/`CB` also arrive asynchronously (card events, heartbeat), so a reader of
the bulk endpoint must parse the stream and skip non-matching packets.

## Reader details

- The reader does not answer card commands until a SIM card is inserted.
- Responses are delayed by one or two read attempts; bulk reads need a
  timeout of at least 1.2 s and each command must be retried a few times.
- The card init (`FE`, `F0`) only takes effect in a healthy reader state;
  a USB reset (`libusb reset`) recovers a stuck reader.
- The device may drop off the bus after heavy command sessions; re-plug
  recovers it.

## Linux usage

`simreader.py` implements this protocol with pyusb:

```
python3 simreader.py info
python3 simreader.py phonebook
python3 simreader.py raw F2
```

Requires pyusb and read/write access to the device node, e.g. udev rule:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="05e3", ATTR{idProduct}=="fd21", MODE="0666"
```
