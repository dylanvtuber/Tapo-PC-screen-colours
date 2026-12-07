Tapo Screen Sync

Make your Tapo smart light strips follow the colours on your PC screen, like an Ambilight / ambient-lighting setup, with a simple desktop app. No hub, no cloud tricks: it talks to your lights directly over your home network.

Unofficial project. Not affiliated with or endorsed by TP-Link or Tapo.

Features

Core

Mirrors your screen's colour onto one or more Tapo lights, in real time
Fast: screen capture and network updates run separately, and each light always receives the newest colour, so nothing queues up and lags behind
Choose which monitor to follow
Colour from the whole screen, screen edges only, or centre only
Ignores black bars on movies and YouTube so letterboxing doesn't dim the lights
Live sliders for brightness, colour boost and smoothing, plus a max brightness cap for night use
One-click presets: Balanced, Movie, Gaming, Music

Setup made easy

Sign-in popup on start: you enter your own Tapo account (nothing is built into the app)
A second popup scans your network and lists only compatible lights, so you never need to look up an IP address. You can still add a light by IP if needed
Auto-reconnects if a light drops off Wi-Fi
Choose what happens when you press Stop: leave the lights, turn them off, or restore how they were
Optional: start syncing when the app opens, minimise on start, skip the light popup

Optional extras

Sound sync: listens to what your PC is playing, learns the tempo, predicts the next beat and pulses the brightness slightly early so it lands on the beat despite network delay. A slider sets how intense the pulse is
AI scene recognition: every ~10 seconds a small screenshot is sent to Claude, which works out what you're watching or playing and suggests a colour palette. Your live colour is nudged toward it for richer, truer colours
Compatible lights

Tapo colour lights: L900, L920, L930, L530, L535, L630. The L900 is the primary target; the others use the same commands but have had less testing. Other Tapo devices (plugs, cameras, white-only bulbs) are hidden from the picker.

Requirements
Windows 10/11 (the screen sync itself is cross-platform in principle, but the launcher and sound sync are Windows-focused)
Python 3.9+ (tick "Add Python to PATH" during install)
Your PC and lights on the same Wi-Fi / network
A Tapo account (the same login you use in the Tapo app)

Python packages (installed automatically by the launcher): tapo, mss, numpy, and optionally pyaudiowpatch for sound sync.

Quick start
Download or clone this repository.
Double-click Run Tapo Screen Sync.bat. The first run installs the dependencies.
Sign in with your Tapo email and password.
Tick the lights you want to use.
Press Start.

Or run it manually:

bash
pip install tapo mss numpy pyaudiowpatch
python tapo_screen_sync.py
Using the app
Tab	What's there
Connection	Signed-in account, chosen lights, monitor selection
Colours	Presets, brightness, max brightness, colour boost, smoothing, colour source, ignore black bars
Extras	AI scene recognition, sound sync + pulse intensity, Stop behaviour, auto-start, minimise

The log at the bottom shows connection problems and errors in red, and an Updates/sec counter shows how fast the lights are actually being updated.

Privacy & security
Your Tapo login is used only on your local network to control your lights. It is saved to a file on your PC only if you tick "Remember me"; otherwise you sign in each time. The file is plain text, so don't share it.
AI scene recognition is off by default. When enabled, it sends a downscaled screenshot of the chosen monitor to Anthropic roughly every 10 seconds. Don't use it with private content on screen. It needs your own Anthropic API key, billed separately from any Claude subscription. The model used is set by AI_MODEL at the top of the script.
Sound sync only analyses the loudness and bass of your system audio locally. Nothing is recorded or sent anywhere.

Settings are stored in tapo_screen_sync_settings.json in your user folder.

Limitations
Lights are updated over an encrypted network request, so expect roughly 5-10 updates per second per light. Sound pulses look best on music below ~140 BPM; faster tracks turn into shimmer
The L900 shows one colour across the whole strip, so you get the screen's average colour, not a left-to-right gradient
Some fullscreen-exclusive games and HDR modes capture as black. Borderless windowed mode usually fixes it
Sound sync uses Windows audio loopback on your default output device. Restart syncing if you switch speakers or headphones
Troubleshooting
Problem	Try this
Window closes instantly	Run the .bat file, or run python tapo_screen_sync.py from Command Prompt, to see the error
python is not recognized	Reinstall Python and tick Add Python to PATH
No lights found	Check the PC is on the same network, check your Tapo email/password (try lowercase email), or use Add by IP in the light picker
"Could not connect"	The light's IP may have changed. Rescan, and consider a DHCP reservation in your router
Sound sync unavailable	Re-run the .bat so pyaudiowpatch installs; it's Windows-only
AI model not found	Change AI_MODEL at the top of tapo_screen_sync.py
Making a standalone .exe
bash
pip install pyinstaller
pyinstaller --onefile --windowed tapo_screen_sync.py

The executable appears in the dist folder.

Status

Early version, developed with AI assistance and tested against a limited range of hardware. Bug reports and pull requests are welcome, especially with your light model and the red log lines from the app.

Credits

Built on the tapo Python library for device control and mss for screen capture.

License

Add a license of your choice (for example MIT) before publishing.
