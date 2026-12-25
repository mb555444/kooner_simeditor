# usb_simreader

Userspace Linux driver for the Kooner/ITL USB SIM reader (USB ID `05e3:fd21`,
the reader shipped with Hama 00092140 / SimEditor IT01 software).

The Windows driver package was extracted from the SimEditor installer into
`windows_driver/ITL1001_05e3-fd21/` (Kooner `knrusb.inf` + installer files).
The device is a dumb USB bridge: on Windows it binds Microsoft's generic
`usbscan.sys` still-image driver, and all SIM logic is done either by the
reader firmware or the SimEditor application.

This repository replaces the Windows driver stack with a small pyusb driver. On
modern Windows (10/11), the legacy `knrusb.inf` / `usbscan.sys` driver stack
frequently fails in Device Manager with **Code 43** (`Windows has stopped this
device because it has reported problems`), making the reader unusable there;
running it on Linux with `libusb`/`pyusb` avoids that stack completely.

## Contents

| Path                    | What                                                    |
|-------------------------|---------------------------------------------------------|
| `simreader.py`          | pyusb driver + CLI (`info`, `phonebook`, `write`, `write-batch`, `delete`, `sms`, `sms-write`, `sms-delete`, `raw`) |
| `PROTOCOL.md`           | Reverse-engineered USB/command protocol                  |
| `captures/`             | Traffic captured from SimEditor against the real reader |
| `windows_driver/`       | Driver package extracted from the Windows installer     |

## Requirements

- Linux with libusb (`python3-usb` or `pip install pyusb`)
- Read/write access to the device node, e.g. udev rule:

  ```
  SUBSYSTEM=="usb", ATTR{idVendor}=="05e3", ATTR{idProduct}=="fd21", MODE="0666"
  ```

## Usage

```
python3 simreader.py info                         # reader status, card init, card reset
python3 simreader.py phonebook [limit]            # read phonebook records (up to 250)
python3 simreader.py write <idx> <name> <number>  # write one phonebook record
python3 simreader.py write-batch <file|->         # write CSV lines: index,name,number
python3 simreader.py delete <idx|start-end> [...] # delete one or more records
python3 simreader.py sms [limit]                  # read SMS records (default 50)
python3 simreader.py sms-write <idx> <num> <text> # write one SMS record
python3 simreader.py sms-delete <idx|start-end>.. # delete one or more SMS records
python3 simreader.py raw <hex>                    # send a raw command, dump the reply
```

Note: PIN-protected SIM cards are not supported. `phonebook` and `sms` stop automatically at the end of the card's slots, and phonebook writes auto-detect the card's `EF_ADN` payload length (e.g. 30 or 33 bytes) unless `--len <N>` is given.

Options:

- `--no-reset`: skip the initial USB reset
- `--len <N>`: skip card-read auto-detection and use an `N`-byte `EF_ADN` payload (e.g. `--len 33`)

Batch writes/deletes open write mode once (`~3.6 entries/sec`, limited by SIM EEPROM write speed) rather than re-initializing per entry:

```
$ printf "1,Alice,+15550100\n2,Bob,+15550101\n" | python3 simreader.py write-batch - --len 33
$ python3 simreader.py delete 1-2 --len 33
```

Example:

```
$ python3 simreader.py phonebook 8
  1 : Alice                +15550100   [41 6c 69 63 65 ff ...]
  2 : Bob                  +15550101   [42 6f 62 ff ...]
  4 : Support              5550199     [53 75 70 70 6f 72 74 ff ...]

$ python3 simreader.py write 1 "Alice" "+15550100"
write 1: ok

$ python3 simreader.py sms-write 1 "+15550100" "Hello SIM SMS!"
sms-write 1: ok

$ python3 simreader.py sms 5
  1 : [unread] +15550100        2026-01-01 12:00:00 Hello SIM SMS!

$ python3 simreader.py sms-delete 1
sms-delete 1: ok
```

## How it was done

1. `knrusb.inf` from the installer showed the device binds `usbscan.sys`.
2. Disassembly of the SimEditor transport layer showed the
   usbscan `IO_BLOCK` register read/write path.
3. SimEditor was run against a stubbed transport layer to log its calls, then
   bridged to the real reader on another machine to capture the full exchange.
4. Disassembly of the SimEditor card logic (`CSimCtrl` / `CSIMCARD_DATA_DN` / `CSIMCARD_DATA_SM`)
   recovered the phonebook write/delete and SMS read/write/delete commands.
5. The resulting protocol was reimplemented with pyusb and verified against
   the hardware.

See `PROTOCOL.md` for the details.
