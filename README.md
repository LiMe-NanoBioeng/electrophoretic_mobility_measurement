# Electrophoretic mobility measurement with Pycro-Manager

Pycro-Manager controls the ORCA-Flash2.8, the Sigma Koki FC-101 XY stage and the Arduino.
The Arduino keeps the stock Micro-Manager sketch and switches the LEDs, the camera trigger
and the LabSmith HVS448 trigger. A Keithley 6487 on its own serial port measures the current.

This is an extension of
[python_electrophoretic_mobility](https://github.com/hshintaku/python_electrophoretic_mobility)
(`gui_camera_led_Mobility.py`). The measurement sequence is the same; the hardware layer is new:

| Original | Extension |
|---|---|
| WF1974 pulses for camera and LED | Arduino pins, switched through Pycro-Manager |
| NI-DAQ line to LabSmith (`l,1` / `l,0`) | Arduino TTL line |
| NI-DAQ demultiplexer for LED colour | one Arduino pin per LED |
| Stage over RS232C, in pulses (`s,...`) | Micro-Manager XY stage, in micrometres |
| Command list text file | `[stage]` and `[protocol]` in `config.toml` |
| PyQt window with exposure fields | `gui.py`, with live images and an INJECT button |
| Images saved by a separate program, `...exposure.txt` log | images, times and settings in one run folder |
| Analysis in MATLAB | `analysis.py` |

Old command lists cannot be run directly, because their stage moves are in controller pulses.

| File | Purpose |
|---|---|
| `config.toml` | all settings; lines marked CHECK depend on your bench |
| `mobility.py` | command line: `gui`, `probe`, `trigger`, `ammeter`, `analyse`, `summary` |
| `gui.py` | live view, LED times, INJECT button |
| `hardware.py`, `experiment.py` | device control, measurement sequence |
| `ammeter.py` | Keithley 6487, current recording |
| `analysis.py` | same method as `MobilityMeasurement.m` |
| `test_mobility.py`, `simulate.py` | tests without hardware |
| `validate_2022.py` | compares the analysis with the 2022 MATLAB results |

## Install

```powershell
conda create -n mobility python=3.12 numpy scipy tifffile matplotlib
conda activate mobility
pip install pycromanager pyserial
```

In Micro-Manager: Tools > Options > tick "Run server on port 4827". Micro-Manager must be open
during a run, and HCImage must be closed because only one program can use the camera.

## Wiring

| Arduino pin | 8 | 9 | 10 | 11 | 12 | 13 |
|---|---|---|---|---|---|---|
| State value | 1 | 2 | 4 | 8 | 16 | 32 |
| Connected to | 365 nm | 470 nm (blue) | 565 nm (green) | 625 nm | **LabSmith In1** | **camera trigger** |

Pin 12 used to switch the bright-field lamp. **Before connecting LabSmith to it:**

1. Unplug the lamp.
2. In Micro-Manager delete the presets that set pin 12: `epiLED / 0_BF`, `epiLED / 5_white` and
   `Channel / 0_20x_BF`. Any of them would trigger LabSmith as soon as the shutter opens.
3. Set `Arduino-Switch` State to 0 and save the configuration. It was 16 (pin 12) on 2026-12-13, so
   pressing Live or Snap in Micro-Manager would have triggered LabSmith.
4. Fit a pull-down resistor on In1 (try 470 ohm to ground). HVS448 inputs read high when nothing
   drives them, and Arduino pins are not driven during a reset. With the Arduino unplugged the input
   must measure below 0.2 V.

Start Micro-Manager **before** putting the LabSmith sequence in its waiting step.

## LabSmith sequence

| Step | Voltages | Switch step |
|---|---|---|
| Load | loading voltages | After trigger: In1 high -> Separate |
| Separate | separation voltages | After trigger: In1 low -> Off |
| Off | all 0 V | Only manually |

In1 is high from the click on INJECT until the recording ends, is stopped, or fails. If the PC or the
program crashes the line can stay high: use the HVS448 front panel.

## Measuring

`python mobility.py gui` (add `--simulate` to try it without hardware)

1. **Start live view.** Blue and green LED images alternate side by side. Nothing is saved.
2. Set the LED times, or press **Match brightness** to shorten the brighter one.
3. Drag a rectangle on an image to choose the detection region. It can also be drawn during the run.
4. Put the LabSmith sequence in its waiting step and tick the box.
5. When the band is in place, press **INJECT**. LabSmith is triggered, recording starts, and after
   `cross_cycles` the stage moves to the detection point. A click during a flash acts when that
   flash ends; time zero is the moment the line actually went high.
6. At the end the line goes low, the stage returns to where it was when the live view started, the
   camera stops and the run is analysed. After an error the stage stays where it is.

**Stop** does the same at any time and keeps what was recorded.
Each run folder holds `images.tif`, `frames.csv`, `current.csv`, `run.json` and the results.

## Current (Keithley 6487)

Connect the meter between the electrode of the reservoir at the far end of the separation channel and
ground. Its input must never be on the high-voltage side. Change the wiring only with the high
voltage disabled.

On the meter: CONFIG > COMM > RS-232, 9600 baud, 8 bits, no parity, TX terminator CR, flow none.
`python mobility.py ammeter` reads it ten times. The port is set under `[ammeter]` in `config.toml`;
`kind = "none"` switches the meter off.

- **Meter** in the window shows the current from the start of the live view. Check it before INJECT.
- About two readings per second are saved in `current.csv`, from 10 s before the injection.
- The field uses the mean from 1 s after the injection to the last arrival, whatever its sign.
- If the meter stops answering, the run continues, the window shows NO READING in red and the program
  keeps trying to reconnect. A gap of more than 5 s is noted in the result.
- **Typed current** is used only if the meter gave nothing usable (no readings, or a mean below 1 nA).
  To overrule a wrong measurement, rename `current.csv`, then type the current in the runs window.
- The program switches zero check off and never touches the voltage source of the 6487.
- While the 6487 measures continuously it ignores all commands, even `*IDN?`. The program sends
  device clear (`^X`) first; other software must do the same.

## Repeated runs and the mean mobility

Tick **Return to live view after each run**. For every repeat: load again, restart the LabSmith
sequence, tick the LabSmith box, press INJECT. **Stop** during the live view ends the series.

Open **Runs and mean mobility...**, tick the repeats and read the mean, SD and 95 % interval.

- Each run uses its own marker and its own current. Correct a typed current in the table, then press
  **Analyse ticked runs again**. This also applies the detection region drawn in the main window.
- Traces are stacked on a mobility axis, not in time, so changes in electroosmotic flow do not smear them.
- Runs without a result, or with missing peaks, are left out and listed with the reason.
- The SD shows the scatter between runs. Errors common to all runs (buffer resistivity, channel
  area, detection distance) are not in it.
- **Save** writes `runs.csv`, `stacked.csv`, `stacked.png` and `summary.json` to `data\summaries`.

## Brightness

The camera exposure is constant (`exposure_ms`). For each frame the camera line and one LED go high
together, and both go low after that LED's own time. The measured LED time is saved per frame.

The camera reads out row by row (22 ms for a full frame), so rows may start exposing at different
times. An LED that starts together with the trigger may then give some rows less light, most of all
with short LED times. Check with a uniformly bright sample: if brightness changes from top to bottom,
set `led_delay_ms = 25`, which lights the LED after all rows have opened.

## No image from the camera

Close the window and run `python mobility.py trigger`. It checks the camera without triggers, then
with the same triggers as a measurement, and names the likely cause. LabSmith is never triggered.

## First run

1. High voltage disabled, lamp unplugged, presets removed as above.
2. With the shutter open, step `Arduino-Switch` State through 1, 2, 4, 8 and check each LED.
3. Check the stage direction and distance with a small move.
4. Do one complete run from the window with high voltage still disabled. Check the LabSmith step
   changes on INJECT and goes to Off at the end.
## Sign of the mobility

`mobility_2022_sign` is L/E (1/t_marker - 1/t), as in the MATLAB script: positive for anions.
`mu_ep` is the physical sign: negative for anions.
