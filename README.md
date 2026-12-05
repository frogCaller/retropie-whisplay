# retropie-whisplay

Use a PiSugar Whisplay HAT as the screen and speakers for RetroPie on a Pi Zero 2 W.

![RetroPie running on a Whisplay HAT](gameplay.gif)

- 1.69" LCD (landscape, 280x240)
- WM8960 speakers
- Button: short press quits the game, hold 3 s to shut down
- Web UI to add games and use your phone as a controller

## Requirements

- Official RetroPie 4.8 image for Pi 2/3/Zero 2 W

## Install

```
git clone https://github.com/frogcaller/retropie-whisplay
cd retropie-whisplay
sudo bash setup.sh
sudo reboot
```

## Web UI

Open `http://<pi-ip>:7077` on your phone or computer.

- **Games:** drop game files in. They go to the right system folder by file type, or pick the system yourself. Restart EmulationStation from the page so they show up.
- **Controller:** if you don't have a USB controller, use your phone sideways. It's already set up for EmulationStation and the emulators. Hotkey + Start quits a game.

## Rotate the screen

```
sudo whisplay-rotate
```

Each run turns the picture 90 degrees. To pick an exact rotation, use `sudo whisplay-rotate 0`, `90`, `180` or `270`. Switching between portrait and landscape reboots the Pi.

Games are stretched to fill the whole screen. To keep a game's original shape instead, open the RetroArch menu (Hotkey + X) → Settings → Video → Scaling → Aspect Ratio.

If you see glitches on the screen, set `WHISPLAY_SPI_HZ=62500000` in `/etc/default/whisplay-lcd`, then run `sudo systemctl restart whisplay-lcd`.

## Uninstall

```
sudo bash setup.sh --uninstall
sudo reboot
```
