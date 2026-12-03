# 3D printer plugin for Deck

A Deck plugin that shows a 3D printer's progress on the deck. It works with printers that run Klipper and Moonraker, the API behind Mainsail and Fluidd.

This is an example of how to write a plugin, not an official or stable one. It's tested on one printer only, and it may change or break without notice. Copy it and change it to suit your printer.

## Widgets

- Print progress, with a countdown to the end of the print and the layer under it
- Print status (the file name), layer, elapsed time and finish time
- Hotend and bed temperatures, with a line at the target and the last 20 minutes for the Graph look, and part fan speed
- Model preview (the slicer's thumbnail) and a webcam snapshot
- Temperatures: a drawing of both heaters over the last 20 minutes, with their targets

All the widgets share one request, so the deck asks the plugin once every few seconds, not once per widget.

The plugin only reads from the printer. No widget can pause, cancel, heat or move anything.

## Install it

It needs Python 3.10 or newer, and nothing else.

In the desktop app, open Integrations → Install plugin, and enter `rylydou/deck-plugin-moonraker` under From GitHub. To try changes, clone this repository and add its folder under From a folder instead. The desktop runs it while the app runs, and the deck reaches it through the desktop. Set the printer's address in the plugin's settings:

- Moonraker address: the default is `http://localhost:7125`, for a desktop that is the printer's own computer.
- Webcam snapshot address: empty uses Mainsail's, on the printer. `none` turns the webcam widget off.

## Run it yourself

To keep it running on a computer that's always on (the printer's own, for example), run it there and add it by address:

```sh
python3 server.py --moonraker http://<printer>:7125
```

Then add `http://<this-computer>:8788/deck` as a plugin: on the deck in Settings → Integrations, or in the desktop editor. The deck talks to the plugin directly, so the plugin must keep running on a computer the deck can reach.

Options:

- `--moonraker`: Moonraker's address. The default is `http://localhost:7125`, for running on the printer's own computer.
- `--webcam`: the webcam's snapshot URL. The default is Mainsail's, on Moonraker's host. Pass `--webcam ""` for no webcam widget.
- `--port`: the plugin's port. The default is 8788.

The model preview needs a slicer that saves thumbnails in the G-code (PrusaSlicer, OrcaSlicer and Cura can). The webcam widget needs a running webcam service, such as Crowsnest.
