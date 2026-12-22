# Solar-Log replacement: old SMA inverters in Home Assistant with a Raspberry Pi

My Solar-Log 500 stopped working, but the SMA Sunny Boys behind it were fine. An old Raspberry Pi now reads them over the same RS485 cable and sends everything to Home Assistant by MQTT. A small OLED shows the production, in the housing of the old Solar-Log.

<img src="images/screen.jpg" width="420" alt="The old Solar-Log 500 housing with the new OLED showing the total production">

The hard part, talking to the inverters, is done by SMA's own YASDI library and [yasdi2mqtt](https://github.com/pkwagner/yasdi2mqtt) by Paul Wagner. This repository adds:

- **Home Assistant discovery.** Every inverter becomes a device by itself, plus one device with the totals.
- **Night and restarts.** Old inverters switch off when it gets dark. Power then becomes 0 W and the meter readings stay, so the Energy dashboard keeps working.
- **Energy today**, per inverter and in total.
- **An OLED screen**, optional, with live values.
- **One installer** for all of it.

> [!CAUTION]
> Solar panels put a dangerous DC voltage on the inverter as long as there is light, also with the mains off. Only open an inverter with AC and DC disconnected, wait as long as its manual says, and hire an electrician if you are not qualified. If a cable to your Solar-Log is already there, you may not have to open anything. You use this at your own risk.

## How it works

```mermaid
flowchart LR
  I[SMA Sunny Boys] <-->|RS485| U[USB adapter]
  U <--> Y[YASDI + yasdi2mqtt]
  Y -->|MQTT| M[MQTT broker]
  M <--> B[sma_bridge.py]
  M --> H[Home Assistant]
  M --> O[sma_oled.py + OLED]
```

YASDI, yasdi2mqtt, `sma_bridge.py` and `sma_oled.py` all run on the Raspberry Pi. It only reads, it never changes a setting of the inverter.

## Hardware

| Part | Notes |
| --- | --- |
| SMA inverters with an RS485 module | Mine: a Sunny Boy 3300 and a 1700. The module (SMA calls it a piggy-back) is inside if a Solar-Log was connected by cable |
| Raspberry Pi | Any model with a network connection. Mine is a very old Model B Rev 2 |
| SD card and power supply for the Pi | |
| USB to RS485 adapter | Mine is a [Waveshare with an FT232 chip](https://www.waveshare.com/wiki/USB_TO_RS485). Linux needs no driver for it |
| Twisted pair cable | Or the cable that is already there |
| Optional: 2.23" OLED, 128x32, SSD1305, I2C | Mine comes from [TinyTronics](https://www.tinytronics.nl/en/displays/oled/2.23-inch-oled-display-128*32-pixels-blue-i2c). It has a pin header, so no soldering |
| Optional: 4 female jumper wires | For the OLED |

You also need Home Assistant with the MQTT integration and a broker, for example the Mosquitto add-on.

## Wiring

![Wiring diagram](wiring.svg)

### Inverters

| SMA terminal | Signal | USB adapter |
| --- | --- | --- |
| 2 | Data+ | A+ |
| 7 | Data- | B- |
| 5 | GND | GND |

The terminal numbers come from the [SMA RS485 cabling guide](https://files.sma.de/downloads/RS485Verkabelung-TI-AU-en-15W.pdf). Check them in the manual of your own inverter.

1. Disconnect the Solar-Log. Two devices that both ask questions on one cable disturb each other.
2. Find out which wire goes to terminal 2, 5 and 7, and connect them to the adapter.
3. With more inverters, the cable goes from one to the next. Only the last one gets jumper A, which is the termination resistor. If this worked with the Solar-Log, leave the jumpers as they are.

### OLED screen (optional)

| OLED | Raspberry Pi |
| --- | --- |
| VCC | Pin 1 (3.3 V) |
| SDA | Pin 3 |
| SCL | Pin 5 |
| GND | Pin 9 |

The screen switches between these pages: power now and energy today, power per inverter, and the total. The photos show my own Dutch version, the files here show English texts.

![Three pages of the OLED screen](images/screen-pages.jpg)

## Installation

1. Create a user for MQTT in Home Assistant, for example `sma`.
2. Put Raspberry Pi OS on the SD card with Raspberry Pi Imager. Set a user, a password and SSH there.
3. Log in to the Pi with SSH and download the files:

   ```bash
   sudo apt update && sudo apt install -y git
   git clone https://github.com/StevieV74/solar-log-replacement-homeassistant.git
   cd solar-log-replacement-homeassistant
   ```

4. Make your own settings file and fill it in:

   ```bash
   cp sma-bridge.conf.example sma-bridge.conf
   nano sma-bridge.conf
   ```

5. Install. Leave out `--oled` if you have no screen. An old Pi needs up to an hour.

   ```bash
   sudo bash install.sh --oled
   ```

6. With a screen, reboot when the installer asks for it. Then test:

   ```bash
   sudo sma-oled scan
   sudo sma-oled test
   sudo systemctl start sma-oled
   ```

7. Check the rest **by daylight**, because the inverters are off at night:

   ```bash
   sudo sma-bridge-status
   ```

The first data can take a few minutes. In Home Assistant, the devices appear under the MQTT integration. For the Energy dashboard, choose **Energy total** of the device **SMA total**.

## What you have to fill in

Everything is in `sma-bridge.conf`. Search for `FILL IN`. The installer refuses to start as long as one is left.

| Setting | What |
| --- | --- |
| `MQTT_HOST` | IP address or name of your MQTT broker |
| `MQTT_USER`, `MQTT_PASSWORD` | The MQTT user from step 1 |
| `INVERTER_COUNT` | How many inverters are on the cable |
| `INVERTER_NAMES` | Optional, later: names per serial number |
| `OLED_LABELS` | Optional, later: short names for the screen |

After the installation, your settings are in `/etc/sma-bridge/sma-bridge.conf`. Only root can read that file. To change something later (leave out `sma-oled` without a screen):

```bash
sudo nano /etc/sma-bridge/sma-bridge.conf
sudo systemctl restart yasdi2mqtt sma-ha-bridge sma-oled
```

## Good to know

- `INVERTER_COUNT` must be right. The total energy only appears when all inverters have been seen once. Otherwise it would jump in the Energy dashboard.
- **Energy today** starts at the first reading, so it is too low on the first day.
- Texts such as the status come from the inverter and are often German. `Mpp` means that it is producing normally.
- Less common values, such as grid frequency and operating hours, are there but disabled. You can enable them in Home Assistant.
- yasdi2mqtt writes its settings to the system log when it starts, **including the MQTT password**. `sma-bridge-status` hides it. Remove it yourself if you share output of `journalctl`, and use a separate MQTT user.

## Troubleshooting

| Problem | Try this |
| --- | --- |
| No inverter seen, by daylight | Swap Data+ and Data-. Check that the Solar-Log is disconnected |
| `Unable to set driver COM1 online` in the log | The USB adapter is not found. Plug it in again, or set `SERIAL_DEVICE` |
| Only one of the inverters | Check `INVERTER_COUNT` and the cable between the inverters |
| `MQTT connection refused` | Check the MQTT user and password |
| `sma-oled scan` finds nothing | Check the four wires, and reboot after the first installation |
| Test frame cut off on the left or right | Set `OLED_XOFFSET` to 0 or 2 |
| Picture upside down | Set `OLED_FLIP=yes` |

I first tried to reuse the original Solar-Log display. I did not get it to work, so I replaced it with the OLED.

## Based on and related projects

- [yasdi2mqtt](https://github.com/pkwagner/yasdi2mqtt) by Paul Wagner: reads the inverters and publishes to MQTT. The installer downloads it
- [yasdi](https://github.com/pkwagner/yasdi), the copy of the YASDI library that yasdi2mqtt uses. YASDI is made by SMA. The installer downloads it
- [YASDI mirror](https://github.com/konstantinblaesi/yasdi) by Konstantin Blaesi: the same SMA library with its documentation
- [Home Assistant MQTT discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery): how the devices appear by themselves

## Photos

<!-- Add photos to the images folder (see images/README.md), then remove the comment marks:
![Inside the housing](images/inside.jpg)
![The RS485 adapter](images/rs485-adapter.jpg)
-->
Photos of the inside will follow.

## Support

Did this save you some time? You can [buy me a coffee](https://buymeacoffee.com/steviev). Questions and improvements are welcome as an issue.

## Status

The files here are a cleaned-up English version of what runs in my house. I tested the installer, the MQTT part and the screen output on a PC with simulated inverters, but I have not installed exactly this version on a Raspberry Pi yet. If something is wrong, please open an issue.

License: [MIT](LICENSE) for the files in this repository. YASDI (LGPL 2.1 or later) and yasdi2mqtt (MIT) are not included, the installer downloads them from their own repositories. Not affiliated with SMA Solar Technology or Solar-Log.
