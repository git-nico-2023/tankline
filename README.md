# Water tank monitor and pump controller

Tankline opens a caretaker dashboard for a raised water tank. The dashboard shows water level, pump state, recent readings and warnings. It also provides manual pump control, automatic filling and alarm acknowledgement. The same controller supports a browser demo and a Raspberry Pi 3 B+ with an ultrasonic sensor, relay, buzzer, buttons and LEDs.

## Open the browser demo

From the project folder, run this with Python 3.9 or later installed. Use `py app.py` if your Windows installation exposes Python through the `py` launcher.

```sh
python app.py
```

Open [the landing page](http://127.0.0.1:8000), then open the dashboard. Simulation supplies the water level and relay state. The dashboard labels the data source so it is clear when it is showing simulated readings. Use `Ctrl+C` in the terminal to stop the server.

Under **Simulation controls**, use **Low**, **Mid-level** and **Full** to set the level. With **Auto** selected, low starts filling and full stops it. Use **Hold level** during a fill to demonstrate the no-rise alarm. To shorten the fault demonstrations, stop the current demo and run one of these commands. Each command uses its own record directory.

```sh
python app.py --dry-run-seconds 5 --max-run-seconds 15 --data-dir data/demo-dry-run
python app.py --max-run-seconds 6 --dry-run-seconds 8 --data-dir data/demo-max-run
```

For the first command, select **Mid-level**, **On**, then **Hold level**. When the control reads **Resume level**, the simulation is already holding the level. For the second command, select **Mid-level** and **On**, then let it run until the six-second timeout. Use **Acknowledge alarm** in **System alerts** before repeating either demonstration.

## Build the Raspberry Pi bench prototype

**Use a separate low-voltage DC lamp, or an LED with a suitable series resistor, to represent the pump.** The assignment prohibits a real pump and mains voltage. Disconnect power while wiring and keep the sensor, Pi and breadboard dry. Start with the relay contacts unloaded and check that the relay stays off before the software runs and when it stops.

The sensor wiring below assumes a standard 5 V HC-SR04. Check the part markings on the sensor, relay and buzzer against their datasheets before powering them. On the Pi, `BCM` identifies a GPIO signal and `Pin` is the position on the 40-pin header. Run `pinout` on Raspberry Pi OS to orient the header. [Raspberry Pi GPIO reference](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#gpio-and-the-40-pin-header)

| Connection | BCM | Pin | Wiring |
| --- | --- | --- | --- |
| HC-SR04 VCC | — | 2 | 5 V supply |
| Sensor and signal ground | — | 6 | Connect the HC-SR04 GND and the breadboard ground rail |
|   TRIG | 23 | 16 | Connect to TRIG |
| HC-SR04 ECHO | 24 | 18 | Connect to the divider midpoint described below |
| Relay control | 17 | 11 | Use a 3.3 V-compatible relay input or a driver with an inactive bias |
| Active buzzer control | 27 | 13 | Use a 3.3 V-compatible driver input. The controller asserts HIGH for an alarm |
| Start button | 5 | 29 | Normally-open button between GPIO and ground. The internal pull-up holds it HIGH when released |
| Stop button | 6 | 31 | Normally-open button between GPIO and ground. The internal pull-up holds it HIGH when released |
| Pump-state LED | 22 | 15 | GPIO through a 470 Ω resistor to LED anode. Connect the cathode to ground |
| Alarm-state LED | 25 | 22 | GPIO through a 470 Ω resistor to LED anode. Connect the cathode to ground |

- **Echo divider.** Connect HC-SR04 ECHO to the midpoint through 1 kΩ. Connect the midpoint to ground through 1.5 kΩ and to GPIO24. At a 5 V echo output, the midpoint is about `5 × 1.5 / (1 + 1.5) = 3.0 V`. The Pi's GPIO pins are 3.3 V only. [HC-SR04 interfacing reference](https://gpiozero.readthedocs.io/en/stable/api_input.html#distancesensor-hc-sr04)
- **Relay module.** Power the module according to its markings. Choose an input circuit that accepts a 3.3 V GPIO signal and holds the relay inactive through boot and shutdown. The software defaults to an active-low GPIO. For an active-high input or an inverting driver in front of an active-low module, use `--relay-active-high`. Connect bench supply `+` to relay `COM`, relay `NO` to the positive lead of the lamp, and the other lamp lead to bench supply `−`. With the relay de-energized, the normally-open contact leaves the lamp off.
- **Buzzer.** For a bare active buzzer, use a transistor or logic-level MOSFET with a pull-down and a supply rated for the buzzer. Share the driver and Pi signal ground and add a flyback diode for an inductive buzzer. The GPIO drives the control input. Follow the module pinout for a buzzer with a built-in driver.

Mount the ultrasonic sensor vertically, centered over a flat target or unobstructed water surface. Measure from the face of the sensor to the target at the intended empty and full marks. Set the full gap with `--full-distance-cm` and set the difference between the two marks with `--tank-depth-cm`. For a desk demonstration, move a flat target toward the sensor to raise the reported level. The controller reads the real echo in this test.

### Start on Raspberry Pi OS

Copy the project folder to the Pi. From that folder on the Pi, install the GPIO package and start the controller with the system Python.

```sh
sudo apt update
sudo apt install python3-lgpio
python3 app.py --hardware pi
```

Open `http://127.0.0.1:8000` in a browser on the Pi. For a browser on another device, run `python3 app.py --hardware pi --host 0.0.0.0` and open `http://<pi-address>:8000` from the same trusted network. The interface can switch the relay, so keep it on your local network. Use `--port 8080` and the corresponding URL if port 8000 is in use.

## Control settings

The PDF leaves the thresholds and timing figures to the project team. These defaults define the prototype. Run `python3 app.py --help` to list the available arguments.

| Option | Default | Reason |
| --- | --- | --- |
| `--tank-depth-cm` | 100 cm | Assumed usable water depth between empty and full |
| `--full-distance-cm` | 10 cm | Keeps the full mark beyond the HC-SR04 nominal 2 cm minimum distance |
| `--low-threshold` | 25% | Starts a fill with about one-quarter of the usable reserve remaining |
| `--high-threshold` | 90% | Stops with 10% usable headroom. The 65-point gap limits relay cycling |
| `--max-run-seconds` | 180 s | Upper bound suitable for a timed bench demonstration |
| `--dry-run-seconds` | 30 s | Allows time for a fill to produce a visible level change before checking for no rise |
| `--min-rise-cm` | 5 cm | Matches the change the assignment asks the sensor design to distinguish |

The controller samples the sensor once a second. With the defaults the full gap is 10 cm, the empty gap is 110 cm, and a measured gap of 60 cm corresponds to 50% water level. The level is calculated as `100 × (empty gap − echo distance) / usable depth`, limited to 0–100%.

The 100 cm usable span contains 20 intervals of 5 cm, or 21 positions including the endpoints. An equivalent digital encoding would need 5 bits because 4 bits give only 16 codes. The HC-SR04 measures digital pulse width and needs no ADC. Sound travels about 343 m/s at room temperature, so a 5 cm height change shifts the round-trip echo time by approximately `2 × 0.05 / 343 = 292 µs`. Confirm the repeatability on the bench by recording several readings at each of two flat-target positions 5 cm apart. [HC-SR04 datasheet](https://cdn.sparkfun.com/datasheets/Sensors/Proximity/HCSR04.pdf)

## Operate the controller

- **Auto** starts the relay at or below 25% and stops it at or above 90% with the default settings. Between the thresholds, the existing relay state holds. On startup, automatic filling can begin after the first valid reading if there is no latched alarm. The low-water warning remains visible while the level is low.
- **On** or the physical **Start** button requests a manual fill. High-level cutoff, sensor protection, maximum runtime and the dry-run check apply during manual fills as well.
- **Off** or the physical **Stop** button stops the relay and leaves automatic filling paused. Select **Auto** when you are ready to resume automatic control. The Stop input takes priority while held. The Start input must settle before a press is accepted to filter contact bounce.
- **Alarms** identify the stop reason. During a fill, the controller checks the level rise in successive 30-second windows. Insufficient rise, reaching the maximum continuous runtime, or losing sensor readings while running stops the pump and latches a fault. After checking the cause, acknowledge the alarm from the dashboard or serial console. Acknowledgement leaves the relay off until you request **On** or **Auto**.
- **Records** are kept across program restarts as JSON Lines in `data/sim-events.jsonl` or `data/pi-events.jsonl`. Use `--data-dir` to select another writable directory. Select **Download event log** to save the caretaker's records as CSV.

### Optional serial demonstration

Use a USB-to-3.3 V TTL UART adapter on the caretaker computer. With both devices powered down, connect adapter RX to Pi GPIO14 (pin 8), adapter TX to GPIO15 (pin 10), and ground to ground. Power the Pi through its own supply and leave the adapter's power lead disconnected. Enable serial hardware and disable the serial login console in `sudo raspi-config`, then reboot. [Raspberry Pi serial configuration](https://www.raspberrypi.com/documentation/computers/configuration.html#enable-or-disable-serial-port)

```sh
sudo apt install python3-serial
python3 app.py --hardware pi --serial-port /dev/serial0
```

Open the adapter port on the computer at 115200 baud, 8 data bits, no parity and 1 stop bit, with flow control off. Send one command per line using LF or CRLF. `STATUS` reads a machine-readable snapshot. `ON`, `OFF`, `AUTO` and `ACK` use the same controls as the dashboard. Each command receives one JSON line with `ok` and either `status` or `error`.

## Demonstrate the assignment behaviour

| Requirement | Bench check |
| --- | --- |
| Continuous measurement and display | At the default calibration, move a flat target from 60 cm to 55 cm. Check that the dashboard rises from about 50% to 55% and adds new samples to the trend. |
| Automatic control with separate thresholds | Select Auto. Move the target past 85 cm to cross below 25%. The lamp turns on. Move it to 55 cm and confirm it stays on. Move it just closer than 20 cm to cross 90% and confirm the lamp turns off. Move back to 55 cm and confirm it stays off. |
| Immediate stop and manual start | Place the target between the thresholds. Press Start, then Stop. Confirm the lamp switches off and stays off after releasing Stop. Hold Stop and press Start to confirm Stop has priority. |
| Dry-run alarm | Place the target between thresholds, start a manual fill, and keep the target fixed. After 30 s the lamp switches off and the dashboard shows the no-rise fault. Check the buzzer, alarm LED and event log. |
| Maximum runtime and acknowledgement | With the lamp circuit, run `python3 app.py --hardware pi --max-run-seconds 6 --dry-run-seconds 8`. Start a manual fill between the thresholds. Confirm the maximum-runtime fault stops the lamp after six seconds, rejects a restart, survives a controller restart, and can be acknowledged with the lamp still off. |
| Caretaker-readable records and serial protocol | Review the fault and stop timestamps in the dashboard, download the CSV and compare a serial `STATUS` response with the dashboard reading. |

The supplied [assignment brief](EMBEDDED%20SYSTEMS%20ASSISGNMENT.pdf) contains Weeks 1–3. The section above covers the controller demonstration, selected thresholds, sensor resolution and pin map. The week's formal submission also calls for a block diagram, resource budget, risk register, comparisons of three boards and three sensors, a configurable LED blink demo and a short pin-manipulation example. The Pi pin map and GPIO code replace the 8051-specific implementation details under the requested hardware change.

## Landing image

The built-in ImageGen tool created [`web/tank-hero.jpg`](web/tank-hero.jpg) from the prompt below.

> Photorealistic editorial architecture photograph for the hero of a water-tank monitoring web app. Landscape approximately 3:2. An attractive deep dark teal, cylindrical ribbed polyethylene rainwater storage tank with a small low lid and a short tidy water supply pipe, on a low pale concrete plinth. Tank in the right 60% of the image, fully framed and prominent. Left side recedes into muted forest-green foliage and a little wild grass. Distant misty green hills in the rural Kenyan highlands, soft cloudy morning daylight, believable subtle shadows and wet vegetation. Beautifully restrained architectural magazine photography, cinematic depth, dark emerald continuous palette with natural highlights. No people, no labels, no words, no brand, no watermark, no collage. Angle slightly from below with clear cylinder silhouette.
