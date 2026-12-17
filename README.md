# PS3 Eye Surveillance

Lightweight surveillance system built with a **PS3 Eye** camera, **PSCam4Win**, **Python**, and a **Telegram bot**.

It detects motion, records video (including the seconds before the motion started), notifies you on Telegram, and lets you watch the camera live from your phone, for example through Tailscale.

The code is commented step by step (in Spanish), so it also works as a learning project for computer vision with OpenCV.

## Features

- **Motion detection** using background subtraction (OpenCV's MOG2), with filters to avoid false alarms.
- **Automatic recording** to MP4 when motion is confirmed, with a few seconds of **pre-recording** so the start of the event isn't lost.
- **Clean videos:** the green boxes and the status text appear on screen and in the live stream, but are not recorded.
- **Telegram notifications** when a recording starts and when it ends.
- **Live stream** (MJPEG) viewable from any browser on your network.
- **Automatic camera reconnection** if the driver hangs or the camera gets unplugged.
- **Measured real FPS:** the video is recorded at the speed the camera actually delivers, so it doesn't play back sped up.

## Requirements

- Windows (it uses DirectShow to access the camera).
- A PS3 Eye camera with the **PSCam4Win** driver installed, so Windows recognizes it as a camera.
- Python 3.9 or newer.
- The `opencv-python` and `flask` libraries.
- Optional: a Telegram bot for notifications, and [Tailscale](https://tailscale.com/) to watch the stream away from home.

## Installation

1. Install the PSCam4Win driver and check that Windows recognizes the camera.
2. Clone or download this repository.
3. Install the dependencies:

```
pip install opencv-python flask
```

## Telegram setup (optional)

If you skip Telegram, the program still works: it just prints a message saying notifications are disabled.

1. In Telegram, talk to [@BotFather](https://t.me/BotFather), create a bot with `/newbot`, and copy the **token**.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in your browser and look for the value of `"chat":{"id": ...}`. That number is your **chat ID**.
4. Save both values as environment variables. In a Windows terminal:

```
setx TELEGRAM_TOKEN "your_token"
setx TELEGRAM_CHAT_ID "your_chat_id"
```

`setx` only affects terminals (or programs, like VS Code) opened **afterwards**, so close and reopen them.

> The token gives full control over your bot. **Never hardcode it or push it to GitHub.** That's why the program reads it from environment variables.

## Usage

```
python ps3eye_surveillance.py
```

- For the first 8 seconds the detector learns what the background looks like (the screen shows `CALENTANDO`, "warming up").
- Then it switches to `VIGILANDO` ("watching"), and when it detects sustained motion it switches to `GRABANDO` ("recording").
- Two windows open: the camera image and the detection mask (useful for understanding how it works).
- To quit, press **`q`** in one of the windows, or `Ctrl+C` in the console. Always exit this way: if you kill the process abruptly, the MP4 of a recording in progress may be left unfinalized and fail to open.

Videos are saved to `Videos\Grabaciones` inside your user folder, with names like `movimiento_2026-12-17_19-35-00.mp4`.

The on-screen labels, console messages, and Telegram notifications are in Spanish.

## Watching the camera live

The program starts a web server on port 8080.

| From where | Address |
|---|---|
| The same PC | `http://localhost:8080` |
| Another device on your WiFi | `http://PC_IP:8080` |
| Phone with Tailscale | `http://PC_TAILSCALE_IP:8080` |

You can find the Tailscale IP (it starts with `100.`) in the Tailscale app, or by running `tailscale ip -4` on the PC. Tailscale must be active on both devices. Use `http`, not `https`.

### Stream security

The stream has **no password**. With `STREAM_HOST = "0.0.0.0"`, anyone on your same network can watch it. If you only use it through Tailscale, set `STREAM_HOST` to your PC's Tailscale IP so it's only reachable from your tailnet.

## Configuration

All parameters are at the top of the script.

| Constant | What it controls |
|---|---|
| `CAMERA_ID` | Camera index (0, 1, 2...). Change it if the wrong camera opens or none does. |
| `WIDTH`, `HEIGHT`, `FPS` | Resolution and frames per second requested from the camera. |
| `MIN_AREA` | Minimum size of a moving region. Lower = more sensitive. |
| `PERSISTENCE_FRAMES` / `PERSISTENCE_WINDOW` | Motion is confirmed if it shows up in X of the last Y frames. |
| `BUFFER_SECONDS` | Seconds of video before the motion that get included in the recording. |
| `STOP_DELAY` | Seconds without motion before the recording stops. |
| `WARMUP_SECONDS` | Initial time spent learning the background. |
| `STREAM_PORT`, `STREAM_HOST` | Port and address where the stream is published. |
| `JPEG_QUALITY`, `STREAM_EVERY_N_FRAMES` | Stream quality and frequency (lower = lighter). |
| `OUTPUT_DIR` | Folder where videos are saved. |

## How it works

For every frame that comes from the camera:

1. A clean copy is stored in a buffer that keeps the last few seconds.
2. The image is downscaled, converted to grayscale, and blurred to reduce noise.
3. The MOG2 detector compares it against the learned background and produces a mask of what changed.
4. The mask is cleaned with morphological operations and contours are extracted.
5. If any contour is larger than `MIN_AREA`, the frame counts as "with motion".
6. If enough recent frames had motion, it is confirmed: the MP4 is opened, the pre-recording buffer is dumped into it, and a Telegram notification is sent.
7. After `STOP_DELAY` seconds without motion, the video is closed and another notification is sent.
8. In parallel, a separate thread publishes the latest frame as the web stream, and another sends the Telegram messages so they never block the capture.

## Troubleshooting

**The camera doesn't open:** try a different `CAMERA_ID` and make sure no other program is using the camera.

**The stream doesn't open from the phone:**
- Check that Tailscale is connected on both devices.
- Windows may be blocking the port: allow Python through the firewall on private networks, or create an inbound rule for port 8080.
- Make sure you type `http://` and not `https://`.
- If the PC goes to sleep, the script and Tailscale disconnect. Set Windows to not sleep while plugged in.

**No Telegram notifications:** check that the environment variables are loaded in a new terminal (`echo %TELEGRAM_TOKEN%` in cmd) and that you have sent at least one message to the bot.

**Too many false alarms:** raise `MIN_AREA` or `PERSISTENCE_FRAMES`. If it detects nothing, lower them instead.
