# Denon AVR-2307CI web remote (RS-232)

A small Python program that talks to the receiver's RS-232 port and serves a
remote-control page you can open on the computer or on your phone. It's handy
for a receiver that came without its remote.

> **Status:** works day to day for power, volume, inputs, surround and tuning.
> Writing presets to the receiver's own memory works too: a list of 14 FM and AM
> stations wrote and was confirmed slot by slot on a real AVR-2307CI. While a
> write runs:
>
> - The volume drops to −70 dB. Muting would be quieter, but the receiver won't
>   store presets while muted. At the end the volume goes back to where it was
>   when the write started, so a change you make during the write is undone.
> - The tuner jumps between stations, so leave the receiver's own controls alone
>   until it's done. The page won't send tuner commands until the write finishes.
> - Each slot takes about 10 s. Slots that already hold the right station are
>   checked and skipped in under a second.
>
> Not yet tried on the real receiver: mono stations, and filling all 56 slots.

Not affiliated with, endorsed by or supported by Denon or Sound United. "Denon"
and "AVR-2307CI" are used only to say which receiver this works with.

* **Listen**: power, volume (with a safety cap), mute, input, surround mode
* **Radio**: tune by frequency, seek, stereo/mono, and named preset buttons
* **Presets**: scan the band, pick any 56 stations, write them to the receiver,
  and read back what's stored there
* **Sound**: channel levels, night mode, Cinema EQ, Room EQ, speakers A/B,
  surround-back mode, audio delay, input mode, Zone 2
* **Settings**: choose which inputs appear and what they're called, the volume
  limit, an on-screen-menu D-pad (stands in for the remote's menu buttons),
  and a raw command console with a live log

## Hardware

The receiver's RS-232 port is a **DB-9 female, wired as DCE**. It uses pins 2/3/5 only,
at 9600 8N1 with no flow control. Any ordinary **USB-to-RS-232 adapter with a male DB-9**
plugs straight in. Don't use a null-modem cable or adapter.
Adapters with an FTDI or genuine Prolific chip work on Linux with no
driver install. The adapter shows up as `/dev/ttyUSB0`.

A PCIe or motherboard serial port works too (`/dev/ttyS*`). The app lists only ports
that really exist. For one of those you need a plain **DB-9 male-to-female straight-through
serial extension cable** (not null-modem). Pin 5 (ground) must be connected: RJ-45 "console"
adapters often leave it out, and then nothing gets through in either direction.

Linux only lets members of the `dialout` group open serial ports:

```bash
sudo usermod -aG dialout $USER
```

Then reboot. Logging out isn't always enough, because the desktop's user session manager
can survive it. Until then you can start the app with
`sg dialout -c "python3 denon_remote.py --port /dev/ttyS0"`.

The only dependency is pyserial:

```bash
sudo apt install python3-serial
```

(or `pip install pyserial`). Python 3.8 or newer.

## Running

```bash
python3 denon_remote.py
```

Open <http://localhost:8023>. The app picks the first `/dev/ttyUSB*`. If it picks the wrong
device, choose another under Settings → Connection, or run `--port /dev/ttyUSB1`.

* `--lan` lets phones and tablets on your home network use it at
  `http://<this-computer's-IP>:8023`. There's no login, so use this only on a trusted network.
* `--sim` runs a built-in fake receiver so you can try everything without the cable.

Your settings and preset list are saved in `~/.config/denon-avr2307/config.json`.

### Start it at boot (systemd)

On Ubuntu and other systemd Linuxes, `systemd/install.sh` sets it up as a service called
`denon-remote`. Run it as yourself, not with sudo; it asks for your password when it needs it:

```bash
systemd/install.sh --lan
```

Leave out `--lan` to keep it to this computer. `--port` and `--http` are passed on too. The
script writes `/etc/systemd/system/denon-remote.service`, shows it to you, then enables and
starts it. The service runs as you (with the `dialout` group added) from this folder, and uses
the same config file as when you run it by hand. Stop any copy you started by hand first; only
one can have the serial port.

```bash
sudo systemctl status denon-remote     # running? last few log lines
sudo systemctl restart denon-remote    # after a git pull, or to pick up a code change
sudo systemctl stop denon-remote       # until the next boot or start
sudo systemctl disable denon-remote    # don't start at boot any more
journalctl -u denon-remote -f          # follow its output
```

If a preset write is running, `stop` lets the current slot finish and puts the volume back
before it exits. To remove the service, run `systemd/install.sh --uninstall`. To change
options such as `--lan`, run the script again with the new ones.

## Fixing the preset problem

Auto Preset fills slots from the bottom of the band up, mostly stopping on noise, so it runs out
of slots before reaching the high frequencies. On the receiver this was tested with, it filled every slot from 87.5 to 102.3 MHz.

**Storing presets over RS-232 works, once you know the trick** (worked out on 2026-12-26). The
protocol PDF only lists `TPMEMORY`; on the AVR-2307CI it acts as the remote's MEMORY button:

| Step | Command | What happens |
|---|---|---|
| 1 | `TP<slot>` | recall the target slot (sets where memory mode opens, if it holds a station on the same band) |
| 2 | `TF<freq>` (and `TMMANUAL` for mono) | tune the station; the receiver answers `TPOFF` |
| 3 | `TPMEMORY` | display shows **STORING STATION**; the cursor opens on slot 1 of that band's last row |
| 4 | `TPUP` / `TPDOWN` | moves the cursor one slot, like CHANNEL + / − |
| 5 | `TPMEMORY` | display shows **STORED**; the receiver answers `SSTPN<slot>…<freq>` |

Things that tripped it up:
- Anything after `TPMEMORY` (`TPMEMORYA3`) is ignored, so the slot has to be reached with `TPUP`.
- Memory mode opens on the slot currently recalled. Once you tune away, it opens on slot 1 of the last recalled row.
- `TP<slot>` inside memory mode recalls that slot instead of choosing it.
- The receiver needs time between steps. `TPMEMORY` within about 2 s of tuning is ignored, and
  so is anything sent within about 2 s after the first `TPMEMORY`. The app waits 3 s and 2.5 s, and
  sends `TPUP` / `TPDOWN` about 1.4 s apart.
- When `TPMEMORY` is ignored, `TPUP` recalls presets instead of
  moving the cursor, which is how the app spots it and retries with a longer wait.
- FM above 107.9 is refused without a reply, so the old slot just gets re-stored.
- Storing into the slot you just recalled, with no retune in between, gets no `SSTPN` reply, so
  the app skips slots that already hold the right station.
- The `SSTPN` reply sometimes comes in pieces first (`SSTPNA1?`, `009090`, then the full line).
- `TPMEMORY` is ignored while the receiver is muted (`MUON`). The app turns the volume down to
  −70 dB instead, and puts it back afterwards.
- Switching band (`TMFM` / `TMAM`) recalls the last preset used on that band, which tells the
  app which row memory mode will open on.
- FM and AM each remember their own last row. That's where memory mode opens after you tune
  away, and `TP<slot>` doesn't change it for the other band.
- `TPUP` / `TPDOWN` walk the cursor through all 56 slots (B8 → C1 tested; G8 → A1 is assumed).

The app does all this for you. It reads each `SSTPN` reply, so if a store lands in the wrong slot
it learns the right starting point and rewrites both slots. AM works the same way (`TF076000` = 760 kHz).

1. **Presets → Import the receiver's presets** (optional) brings in what's stored now.
2. **Weed out weak stations → Review my list:** listen to each one and press K (keep), D (drop),
   M (keep in mono), T (hear in mono first) or B (back).
3. **Scan FM band**, then **Review scan results** to add the stations above 102.3.
   **Add by frequency** adds any the seek skipped.
4. **Write to receiver.** About 10 s per slot (slots already right are skipped), with the volume
   turned right down meanwhile. Only your stations' slots are written. Unused slots can't be
   emptied over RS-232: either set **Preset Skip** for them in the receiver's on-screen setup
   (the front panel then skips them), or tick "also overwrite unused slots" to fill them with
   copies of your stations.

The **Radio** tab's buttons tune by frequency either way, so they work even before you write.

## What the receiver can't do over RS-232

* **Hide unused inputs.** The receiver has no such setting at all, so the app only shows
  the inputs you tick in Settings → Inputs.
* **Rename inputs, assign HDMI or digital inputs, preset skip, preset names, speaker
  setup.** These are only in the on-screen setup menu. Settings → *On-screen setup menu*
  gives you the remote's ▲▼◀▶/OK/menu buttons for it.

## Files

* `denon_remote.py`: web server and command-line entry point
* `denon_avr/avr.py`: serial protocol, status tracking and value conversions
* `denon_avr/tasks.py`: band scan, preset write (with confirmation), preset read
* `denon_avr/simulator.py`: fake receiver used by `--sim`
* `denon_avr/static/index.html`: the remote-control page
* `systemd/install.sh`: installs or removes the start-at-boot service

## References

Denon's documents for this model aren't included here because they're Denon's copyright.
Look up "AVR-2307CI owner's manual" and "AVR-2307CI RS-232 protocol" (protocol version 4.8.0)
on Denon's support site or a manual archive.

## Credits and license

Written with Claude (Anthropic) from Denon's RS-232 protocol document and owner's manual, then
tested on a real AVR-2307CI. Released under the [MIT License](LICENSE).
