# Notes for Claude

## Running commands on the Raspberry Pi bridge

Whenever instructions include commands to run on the Pi, start them with the
SSH step, so they can be followed from the PC as written:

```bash
ssh pi@192.168.1.73
```

then the Pi commands, for example:

```bash
sudo poollogic-update
journalctl -u poollogic -n 30 --no-pager
```

- 192.168.1.73 is the Pi's last known address (bridge at http://192.168.1.73:8080).
  If it stops answering, `ssh pi@poollogic.local` is the fallback.
- 192.168.1.55 is the ScreenLogic adapter, not the Pi.
- The Pi updates from GitHub (`main`): changes are committed and pushed from the
  PC first, then `sudo poollogic-update` on the Pi.
