"""
Tapo Screen Sync - mirrors your screen colours onto Tapo L900 strips.
Run it with "Run Tapo Screen Sync.bat" (installs what it needs, then opens the app).

Fast by design:
  * Screen capture runs in its own thread, so it never waits on the network.
  * Each strip has its own sender that always sends the NEWEST colour the moment
    the previous update finishes (old frames are dropped, nothing lags behind).
  * Colour + brightness go out as ONE request where possible.

Everyone signs in with their OWN Tapo account (no login is built into this file), then picks
which of their compatible lights to use from a list the app finds on the network.

Extras (all in the app window):
  * AI scene recognition, sound sync with predictive beat pulsing
  * Presets, colour source (whole screen / edges / centre), ignore black bars, max brightness
  * Restore/turn off lights on Stop, auto-reconnect, start on launch, minimise on start
"""

import asyncio
import base64
import colorsys
import json
import math
import os
import queue
import re
import socket
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from tkinter import ttk

import mss
import mss.tools
import numpy as np
from tapo import ApiClient

SETTINGS_PATH = os.path.join(os.path.expanduser("~"), "tapo_screen_sync_settings.json")

SOURCES = ["Whole screen", "Screen edges", "Centre only"]
STOP_LEAVE, STOP_OFF, STOP_RESTORE = "Leave lights as they are", "Turn lights off", "Restore how they were"
STOP_OPTIONS = [STOP_LEAVE, STOP_OFF, STOP_RESTORE]

# Colour lights this app can drive: (text found in the model name, tapo handler to use)
COMPATIBLE = (("L930", "l930"), ("L920", "l920"), ("L900", "l900"),
              ("L630", "l630"), ("L535", "l530"), ("L530", "l530"))

PRESETS = {
    "Balanced": {"brightness": 1.0, "boost": 1.3, "smoothing": 0.6, "pulse": 0.6},
    "Movie":    {"brightness": 0.8, "boost": 1.2, "smoothing": 0.85, "pulse": 0.3},
    "Gaming":   {"brightness": 1.1, "boost": 1.6, "smoothing": 0.3, "pulse": 0.6},
    "Music":    {"brightness": 1.0, "boost": 1.5, "smoothing": 0.5, "pulse": 0.9},
}

DEFAULTS = {
    "remember": False,          # keep the Tapo login on this PC? (off unless you tick it)
    "email": "",
    "password": "",
    "devices": [],              # lights you picked: [{"ip":..., "model":..., "name":...}]
    "skip_picker": False,
    "monitor": 1,
    "brightness": 1.0,
    "boost": 1.3,
    "smoothing": 0.6,
    "pulse": 0.6,
    "maxb": 100,
    "preset": "Balanced",
    "source": SOURCES[0],
    "ignore_bars": True,
    "on_stop": STOP_LEAVE,
    "use_ai": False,
    "use_audio": False,
    "api_key": "",
    "autostart": False,
    "minimise": False,
}

CAPTURE_INTERVAL = 1 / 60   # screen is sampled up to ~60 times a second
SAMPLE_STEP = 24            # sample every Nth pixel (speed vs accuracy)
MIN_CHANGE = 1              # send whenever hue/sat/brightness moves by this much
BAR_THRESHOLD = 12          # pixels darker than this count as a black bar

AI_MODEL = "claude-haiku-5-5"   # fast + cheap model used for scene recognition
AI_INTERVAL = 10                # seconds between AI checks
AI_SNAP = 0.55                  # how strongly live colour is pulled toward the AI palette (0-1)
AI_PROMPT = (
    "You are the brain of an ambient-lighting app that colours LED strips behind a monitor. "
    "Look at this screenshot. Work out what is on screen (a specific game, a YouTube video, film, "
    "show, or an app/website) and name it if you recognise it; otherwise describe it generically. "
    "Then choose colours for the room lighting that best capture the look and mood of this content. "
    "Reply with ONLY a JSON object, no other text: "
    '{"what": "short description, e.g. Minecraft - forest at dusk", "mood": "2-3 words", '
    '"palette": [[r,g,b], ...] (2 to 5 key colours, 0-255 each, vivid and true to the content), '
    '"saturation_multiplier": number 0.7-1.4, "brightness_multiplier": number 0.5-1.2}'
)


# ----------------------------- colour helpers -----------------------------
def crop_black_bars(px, thresh=BAR_THRESHOLD):
    """Trim black letterbox/pillarbox bars so they don't drag the average dark."""
    lum = px.max(axis=2)
    rows = np.where(lum.max(axis=1) > thresh)[0]
    cols = np.where(lum.max(axis=0) > thresh)[0]
    if rows.size == 0 or cols.size == 0:
        return px
    return px[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]


_mask_cache = {}


def source_mask(h, w, source):
    key = (h, w, source)
    if key not in _mask_cache:
        m = np.zeros((h, w), dtype=bool)
        if source == "Screen edges":
            bh, bw = max(1, int(h * 0.2)), max(1, int(w * 0.2))
            m[:bh, :] = True
            m[-bh:, :] = True
            m[:, :bw] = True
            m[:, -bw:] = True
        else:  # Centre only
            m[h // 4: max(h // 4 + 1, 3 * h // 4), w // 4: max(w // 4 + 1, 3 * w // 4)] = True
        _mask_cache[key] = m
    return _mask_cache[key]


def average_colour(sct, monitor, source="Whole screen", ignore_bars=True):
    shot = np.asarray(sct.grab(monitor))  # BGRA
    px = shot[::SAMPLE_STEP, ::SAMPLE_STEP, :3]
    if ignore_bars:
        px = crop_black_bars(px)
    if source != "Whole screen":
        sel = px[source_mask(px.shape[0], px.shape[1], source)]
        if sel.size:
            px = sel
    mean = px.reshape(-1, 3).mean(axis=0)
    return mean[::-1]  # -> RGB


def to_tapo(rgb, boost, brightness):
    r, g, b = (rgb / 255.0).tolist()
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    s = min(1.0, s * boost)
    bright = max(1, min(100, int(round(v * 100 * brightness))))
    return int(round(h * 360)) % 360, int(round(s * 100)), bright


def hex_colour(rgb):
    r, g, b = [max(0, min(255, int(c))) for c in rgb]
    return f"#{r:02x}{g:02x}{b:02x}"


def changed(new, old):
    if old is None:
        return True
    dh = min(abs(new[0] - old[0]), 360 - abs(new[0] - old[0]))
    return dh >= MIN_CHANGE or abs(new[1] - old[1]) >= MIN_CHANGE or abs(new[2] - old[2]) >= MIN_CHANGE


def snap_to_palette(rgb, palette, weight):
    """Pull the live colour toward the closest AI palette colour (keeps live brightness).
    Grey/black scenes are left alone so the lights don't invent colour."""
    if not palette:
        return rgb
    h, s, v = colorsys.rgb_to_hsv(*(rgb / 255.0).tolist())
    best, best_d = None, 9.0
    for pr, pg, pb in palette:
        ph, ps, _ = colorsys.rgb_to_hsv(pr / 255.0, pg / 255.0, pb / 255.0)
        dh = min(abs(ph - h), 1 - abs(ph - h))
        d = dh + 0.3 * abs(ps - s)
        if d < best_d:
            best, best_d = (ph, ps), d
    ph, ps = best
    w = weight * min(1.0, s / 0.12)
    dh = ((ph - h + 0.5) % 1.0) - 0.5
    h2 = (h + w * dh) % 1.0
    s2 = s + w * (ps - s)
    r, g, b = colorsys.hsv_to_rgb(h2, s2, v)
    return np.array([r, g, b]) * 255.0


# ----------------------------- AI scene recognition -----------------------
def grab_png(sct, monitor, max_w=640):
    shot = np.asarray(sct.grab(monitor))  # BGRA
    step = max(1, shot.shape[1] // max_w)
    rgb = np.ascontiguousarray(shot[::step, ::step, 2::-1])
    h, w = rgb.shape[:2]
    return mss.tools.to_png(rgb.tobytes(), (w, h)), rgb[::6, ::6].astype(np.int16)


def parse_ai_reply(text):
    """Turn the model's reply into a safe, clamped profile dict."""
    start, end = text.find("{"), text.rfind("}")
    data = json.loads(text[start:end + 1])
    palette = []
    for c in (data.get("palette") or [])[:5]:
        try:
            palette.append(tuple(max(0, min(255, int(v))) for v in c[:3]))
        except Exception:
            pass

    def clamp(x, lo, hi, default=1.0):
        try:
            return max(lo, min(hi, float(x)))
        except Exception:
            return default

    return {
        "what": str(data.get("what", "")).strip()[:80],
        "mood": str(data.get("mood", "")).strip()[:40],
        "palette": palette,
        "sat": clamp(data.get("saturation_multiplier"), 0.7, 1.4),
        "bri": clamp(data.get("brightness_multiplier"), 0.5, 1.2),
    }


def ask_claude(api_key, png_bytes):
    body = {
        "model": AI_MODEL,
        "max_tokens": 300,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": base64.b64encode(png_bytes).decode()}},
                {"type": "text", "text": AI_PROMPT},
            ],
        }],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json", "x-api-key": api_key,
                 "anthropic-version": "2023-06-01"},
    )
    with urllib.request.urlopen(req, timeout=40) as resp:
        data = json.load(resp)
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return parse_ai_reply(text)


def ai_loop(monitor_idx, api_key, shared, log, ai_cb, stop):
    last_thumb = None
    try:
        with mss.mss() as sct:
            idx = monitor_idx if 0 <= monitor_idx < len(sct.monitors) else 1
            monitor = sct.monitors[idx]
            log(f"AI scene recognition on (checks about every {AI_INTERVAL}s).")
            while not stop.is_set():
                png, thumb = grab_png(sct, monitor)
                if (last_thumb is not None and thumb.shape == last_thumb.shape
                        and float(np.abs(thumb - last_thumb).mean()) < 4):
                    stop.wait(AI_INTERVAL)   # screen barely changed - save a call
                    continue
                try:
                    profile = ask_claude(api_key, png)
                except urllib.error.HTTPError as exc:
                    try:
                        msg = json.loads(exc.read().decode())["error"]["message"]
                    except Exception:
                        msg = exc.reason
                    log(f"ERROR from AI service ({exc.code}): {msg}")
                    if exc.code in (401, 403):
                        log("  -> Check your API key. AI recognition is off for this session.")
                        return
                    if exc.code == 404:
                        log(f"  -> Model '{AI_MODEL}' not found. Change AI_MODEL at the top of the script.")
                        return
                    stop.wait(30)
                    continue
                except Exception as exc:
                    log(f"ERROR talking to AI service: {exc}")
                    stop.wait(30)
                    continue
                last_thumb = thumb
                shared["ai"] = profile
                label = profile["what"] or "unknown"
                if profile["mood"]:
                    label += f" ({profile['mood']})"
                log(f"AI sees: {label}")
                ai_cb(label)
                stop.wait(AI_INTERVAL)
    except Exception as exc:
        log(f"ERROR in AI scene recognition: {exc}")


# ----------------------------- sound: predictive beat tracker -------------
class AudioBeat:
    """Listens to system sound (Windows loopback), learns the tempo and predicts the next beat."""

    def __init__(self, log):
        self.log = log
        self.lock = threading.Lock()
        self.onsets = deque(maxlen=32)
        self.period = None
        self.ref = 0.0
        self.locked = False
        self.last_onset = -999.0
        self.avg = 0.0
        self.warm = 0
        self.win = None
        self.mask = None
        self.pa = None
        self.stream = None
        self._cont = 0

    # --- capture ---
    def start(self):
        try:
            import pyaudiowpatch as pyaudio
        except ImportError:
            self.log("ERROR: sound sync needs 'pyaudiowpatch' (the .bat installs it). Continuing without sound.")
            return False
        try:
            self.pa = pyaudio.PyAudio()
            wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            dev = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
            if not dev.get("isLoopbackDevice"):
                for lb in self.pa.get_loopback_device_info_generator():
                    if dev["name"] in lb["name"]:
                        dev = lb
                        break
                else:
                    raise RuntimeError("no loopback device found for your speakers/headphones")
            self.rate = int(dev["defaultSampleRate"])
            self.channels = int(dev["maxInputChannels"])
            self._cont = pyaudio.paContinue
            self.stream = self.pa.open(
                format=pyaudio.paInt16, channels=self.channels, rate=self.rate,
                frames_per_buffer=1024, input=True, input_device_index=dev["index"],
                stream_callback=self._callback,
            )
            self.log(f"Listening to system sound: {dev['name']}")
            return True
        except Exception as exc:
            self.log(f"ERROR starting sound capture: {exc}")
            self.stop()
            return False

    def stop(self):
        try:
            if self.stream:
                self.stream.stop_stream()
                self.stream.close()
        except Exception:
            pass
        try:
            if self.pa:
                self.pa.terminate()
        except Exception:
            pass
        self.stream = self.pa = None

    def _callback(self, in_data, frame_count, time_info, status):
        try:
            x = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
            if self.channels > 1:
                x = x[: len(x) - len(x) % self.channels].reshape(-1, self.channels).mean(axis=1)
            n = len(x)
            if self.win is None or len(self.win) != n:
                self.win = np.hanning(n).astype(np.float32)
                freqs = np.fft.rfftfreq(n, 1.0 / self.rate)
                self.mask = (freqs >= 40) & (freqs <= 200)
            spec = np.abs(np.fft.rfft(x * self.win))
            bass = float(spec[self.mask].sum()) / n
            level = float(np.sqrt(np.mean(x * x)))
            self._process(bass, level, time.perf_counter() - 0.5 * n / self.rate)
        except Exception:
            pass
        return (None, self._cont)

    # --- beat detection + prediction ---
    def _process(self, bass, level, now):
        self.avg = 0.97 * self.avg + 0.03 * bass
        if self.warm < 50:           # let the running average settle first (~1 s)
            self.warm += 1
            return
        if level < 0.001:            # silence
            return
        if bass > self.avg * 1.4 + 0.0015 and now - self.last_onset > 0.22:
            self._on_onset(now)

    def _on_onset(self, now):
        with self.lock:
            self.last_onset = now
            self.onsets.append(now)
            self._update_period()
            if self.locked and self.period:
                k = round((now - self.ref) / self.period)
                pred = self.ref + k * self.period
                err = now - pred
                if abs(err) < 0.2 * self.period:
                    self.ref = pred + 0.35 * err      # nudge phase toward the real beat
            else:
                self.ref = now

    def _update_period(self):
        ons = list(self.onsets)[-17:]
        if len(ons) < 6:
            return
        ivs = []
        for a, b in zip(ons, ons[1:]):
            iv = b - a
            if iv > 2.5:
                continue
            while iv < 0.33:
                iv *= 2
            while iv > 0.9:
                iv /= 2
            ivs.append(iv)
        if len(ivs) < 5:
            return
        med = float(np.median(ivs))
        consistency = sum(1 for iv in ivs if abs(iv - med) < 0.08 * med) / len(ivs)
        if consistency >= (0.35 if self.locked else 0.6):
            if self.locked and self.period:
                self.period = 0.8 * self.period + 0.2 * med
            else:
                self.period = med
                self.ref = ons[-1]
                self.locked = True
        else:
            self.locked = False

    def pulse_env(self, now, lead):
        """0..1 envelope: 1 right on the (predicted) beat, fading away after. None = no music."""
        with self.lock:
            if self.locked and self.period and now - self.last_onset < max(2.5, 3 * self.period):
                t = now + lead                     # the moment the strip will actually show this
                n = math.floor((t - self.ref) / self.period)
                dt = t - (self.ref + n * self.period)
                tau = min(0.18, 0.45 * self.period)
            elif now - self.last_onset < 1.2:      # not locked on a tempo yet: react to beats
                dt = max(0.0, now - self.last_onset)
                tau = 0.15
            else:
                return None
        return math.exp(-dt / tau)


# ----------------------------- which lights are compatible ----------------
# model prefix -> name of the matching handler in the `tapo` library (colour lights only)
HANDLERS = {"L530": "l530", "L535": "l530", "L630": "l630", "L900": "l900", "L920": "l920", "L930": "l930"}


def handler_for(model):
    """Handler name for a compatible colour light, or None if the app can't control that model."""
    m = (model or "").upper().replace(" ", "")
    for prefix, name in HANDLERS.items():
        if m.startswith(prefix):
            return name
    return None


def ip_sort_key(ip):
    try:
        return tuple(int(p) for p in ip.split("."))
    except ValueError:
        return (999, 999, 999, 999)


def decode_name(raw):
    """Tapo stores nicknames base64-encoded in the raw device info."""
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8").strip()
    except Exception:
        return str(raw or "").strip()


async def identify(client, ip):
    """Return (model, nickname) for a Tapo device at ip, or None if it isn't a Tapo device
    (or your login is rejected)."""
    generic = getattr(client, "generic_device", None)
    if generic:
        try:
            gen = await asyncio.wait_for(generic(ip), 8)
            raw = await asyncio.wait_for(gen.get_device_info_json(), 8)
            data = raw if isinstance(raw, dict) else json.loads(raw)
            return str(data.get("model", "") or ""), decode_name(data.get("nickname", ""))
        except (AttributeError, TypeError):
            pass                      # older tapo version: use the fallback below
        except Exception:
            return None
    try:
        dev = await asyncio.wait_for(client.l900(ip), 8)
        info = await asyncio.wait_for(dev.get_device_info(), 8)
        return str(getattr(info, "model", "") or ""), str(getattr(info, "nickname", "") or "").strip()
    except Exception:
        return None


async def open_device(client, light):
    name = handler_for(light.get("model")) or "l900"
    return await getattr(client, name)(light["ip"])


# ----------------------------- finding lights on the network --------------
def local_subnet_ips():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))      # no packet is sent; this just picks the right network card
        me = s.getsockname()[0]
    except OSError:
        me = socket.gethostbyname(socket.gethostname())
    finally:
        s.close()
    base = me.rsplit(".", 1)[0]
    return me, base, [f"{base}.{i}" for i in range(1, 255) if f"{base}.{i}" != me]


def scan_open(ips, port=80, timeout=0.4):
    def check(ip):
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return ip
        except OSError:
            return None

    with ThreadPoolExecutor(64) as ex:
        return [ip for ip in ex.map(check, ips) if ip]


async def discover_lights(email, password, log, status=lambda text: None):
    """Scan the network. Returns (compatible_lights, number_of_incompatible_tapo_devices_hidden)."""
    me, base, ips = local_subnet_ips()
    status(f"Scanning {base}.1-254 for smart lights (about 10 seconds)...")
    hosts = await asyncio.to_thread(scan_open, ips)
    if not hosts:
        log("ERROR: nothing answered the scan. Check this PC is on the same Wi-Fi/router as your lights.")
        return [], 0
    status(f"Checking {len(hosts)} device(s)...")
    client = ApiClient(email, password)
    sem = asyncio.Semaphore(8)

    async def probe(ip):
        async with sem:
            return ip, await identify(client, ip)

    lights, hidden = [], 0
    for ip, res in await asyncio.gather(*(probe(ip) for ip in hosts)):
        if not res:
            continue
        model, name = res
        if handler_for(model):
            lights.append({"ip": ip, "model": model, "name": name or model})
        else:
            hidden += 1
            log(f"{ip}: Tapo device ({model or 'unknown model'}) is not a compatible light, so it's hidden.")
    lights.sort(key=lambda l: ip_sort_key(l["ip"]))
    return lights, hidden


# ----------------------------- Tapo / sync logic --------------------------
async def snapshot(dev):
    """Remember how a light was set before we touched it (for 'Restore how they were')."""
    try:
        info = await asyncio.wait_for(dev.get_device_info(), 5)
        return {
            "on": bool(getattr(info, "device_on", True)),
            "bri": getattr(info, "brightness", None),
            "hue": getattr(info, "hue", None),
            "sat": getattr(info, "saturation", None),
            "ct": getattr(info, "color_temp", None),
        }
    except Exception:
        return None


async def restore(dev, snap):
    if not snap:
        return False
    if not snap["on"]:
        await dev.off()
        return True
    if snap["ct"]:
        await dev.set_color_temperature(int(snap["ct"]))
    elif snap["hue"] is not None and snap["sat"] is not None:
        await dev.set_hue_saturation(int(snap["hue"]), int(snap["sat"]))
    if snap["bri"]:
        await dev.set_brightness(int(snap["bri"]))
    return True


async def connect_all(client, lights, log, prepare=False):
    """Returns [(ip, device, snapshot)]. prepare=True also remembers the old state and switches the light on."""
    devices = []
    for light in lights:
        ip = light["ip"]
        try:
            dev = await open_device(client, light)
            snap = None
            if prepare:
                snap = await snapshot(dev)
                await dev.on()
            devices.append((ip, dev, snap))
            log(f"Connected to {light.get('name') or ip} ({ip})")
        except Exception as exc:
            log(f"ERROR connecting to {ip}: {exc}")
            log("  -> Check your Tapo login, and that this PC is on the same Wi-Fi as the light.")
    return devices


async def test_connection(email, password, lights, log):
    client = ApiClient(email, password)
    return await connect_all(client, lights, log)


async def send_colour(dev, hsb, last, mode, log, ip):
    h, s, b = hsb
    if mode["builder"]:
        try:
            # one request for colour + brightness (fastest)
            await dev.set().hue_saturation(h, s).brightness(b).send(dev)
            return
        except (AttributeError, TypeError):
            mode["builder"] = False
            log(f"{ip}: single-request mode not supported by this tapo version, using two-step updates.")
    # fallback: only send the parts that actually changed
    if last is None or last[0] != h or last[1] != s:
        await dev.set_hue_saturation(h, s)
    if last is None or last[2] != b:
        await dev.set_brightness(b)


async def sender(ip, devmap, client, lights, params, shared, audio, log, stop):
    """Keeps one light up to date as fast as it will accept updates (and reconnects if it drops)."""
    last = None
    fails = 0
    mode = {"builder": hasattr(devmap[ip], "set")}
    while not stop.is_set():
        rgb = shared["rgb"]
        if rgb is None:
            await asyncio.sleep(0.01)
            continue
        ai = shared["ai"]
        h, s, b = to_tapo(rgb, params["boost"] * ai["sat"], params["brightness"] * ai["bri"])
        if audio is not None:
            env = audio.pulse_env(time.perf_counter(), min(0.4, max(0.03, shared["latency"])))
            if env is not None:
                strength = params["pulse"]
                b = max(1, min(100, int(round(b * ((1 - strength) + strength * env)))))
        b = max(1, min(int(params["maxb"]), b))
        hsb = (h, s, b)
        if not changed(hsb, last):
            await asyncio.sleep(0.005)
            continue
        try:
            t0 = time.perf_counter()
            await send_colour(devmap[ip], hsb, last, mode, log, ip)
            shared["latency"] = 0.8 * shared["latency"] + 0.2 * (time.perf_counter() - t0)
            last = hsb
            fails = 0
            shared["sent"] += 1
        except Exception as exc:
            fails += 1
            if fails == 1 or fails % 10 == 0:
                log(f"ERROR updating {ip}: {exc}")
            if fails % 3 == 0:               # try a fresh connection every few failures
                try:
                    dev = await open_device(client, lights[ip])
                    await dev.on()
                    devmap[ip] = dev
                    mode["builder"] = hasattr(dev, "set")
                    last = None
                    fails = 0
                    log(f"Reconnected to {ip}")
                except Exception:
                    pass
            await asyncio.sleep(0.5)


def capture_loop(monitor_idx, shared, params, log, colour_cb, stop):
    """Runs in its own thread so screen grabbing never delays network sends."""
    try:
        with mss.mss() as sct:
            idx = monitor_idx if 0 <= monitor_idx < len(sct.monitors) else 1
            monitor = sct.monitors[idx]
            log(f"Syncing from monitor {idx} ({monitor['width']}x{monitor['height']}). Press Stop to end.")
            smoothed = None
            last_ui = 0.0
            while not stop.is_set():
                t = time.perf_counter()
                rgb = average_colour(sct, monitor, params["source"], params["bars"])
                palette = shared["ai"]["palette"]
                if palette:
                    rgb = snap_to_palette(rgb, palette, AI_SNAP)
                a = params["smoothing"]
                smoothed = rgb if smoothed is None else smoothed * a + rgb * (1 - a)
                shared["rgb"] = smoothed
                if t - last_ui > 0.1:
                    colour_cb(hex_colour(smoothed))
                    last_ui = t
                wait = CAPTURE_INTERVAL - (time.perf_counter() - t)
                if wait > 0:
                    time.sleep(wait)
    except Exception as exc:
        log(f"ERROR capturing screen: {exc}")
        stop.set()


async def sync_loop(cfg, params, shared, log, colour_cb, ai_cb, stop):
    client = ApiClient(cfg["email"], cfg["password"])
    found = await connect_all(client, cfg["lights"], log, prepare=True)
    if not found:
        log("No lights connected, so nothing to sync.")
        return
    lights = {l["ip"]: l for l in cfg["lights"]}
    devmap = {ip: dev for ip, dev, _ in found}
    snaps = {ip: snap for ip, _, snap in found}
    shared["rgb"] = None
    shared["sent"] = 0
    shared["latency"] = 0.15
    shared["ai"] = {"what": "", "mood": "", "palette": [], "sat": 1.0, "bri": 1.0}

    audio = None
    if cfg["audio"]:
        audio = AudioBeat(log)
        if not audio.start():
            audio = None
    if cfg["ai"]:
        threading.Thread(target=ai_loop, args=(cfg["monitor"], cfg["api_key"], shared, log, ai_cb, stop),
                         daemon=True).start()

    cap = threading.Thread(target=capture_loop,
                           args=(cfg["monitor"], shared, params, log, colour_cb, stop), daemon=True)
    cap.start()
    try:
        await asyncio.gather(*(sender(ip, devmap, client, lights, params, shared, audio, log, stop)
                               for ip in devmap))
    finally:
        stop.set()
        cap.join(timeout=2)
        if audio:
            audio.stop()
        how = params["on_stop"]
        for ip, dev in devmap.items():
            try:
                if how == STOP_OFF:
                    await asyncio.wait_for(dev.off(), 6)
                    log(f"{ip}: turned off")
                elif how == STOP_RESTORE:
                    if await asyncio.wait_for(restore(dev, snaps.get(ip)), 8):
                        log(f"{ip}: restored to how it was")
                    else:
                        log(f"{ip}: couldn't read its old settings, left as is")
            except Exception as exc:
                log(f"ERROR finishing {ip}: {exc}")


# ----------------------------- the app window -----------------------------
BOLD = ("TkDefaultFont", 11, "bold")


class App:
    def __init__(self, root):
        self.root = root
        self._applying = True      # True while building / applying presets (stops slider -> "Custom")
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.thread = None
        self.scales = {}
        self.shared = {"rgb": None, "sent": 0, "latency": 0.15,
                       "ai": {"what": "", "mood": "", "palette": [], "sat": 1.0, "bri": 1.0}}
        self.last_sent = 0
        self.settings = dict(DEFAULTS)
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                self.settings.update(json.load(f))
        except Exception:
            pass
        st = self.settings

        # Your Tapo login is only kept if you ticked "Remember me" last time.
        self.creds = {"email": "", "password": ""}
        if st.get("remember") and st.get("email") and st.get("password"):
            self.creds = {"email": st["email"], "password": st["password"]}
        self.lights = [l for l in (st.get("devices") or [])
                       if isinstance(l, dict) and l.get("ip") and l.get("model")]

        self.params = {k: float(st[k]) for k in ("brightness", "boost", "smoothing", "pulse", "maxb")}
        self.params["source"] = st["source"] if st["source"] in SOURCES else SOURCES[0]
        self.params["bars"] = bool(st["ignore_bars"])
        self.params["on_stop"] = st["on_stop"] if st["on_stop"] in STOP_OPTIONS else STOP_LEAVE

        root.title("Tapo Screen Sync")
        root.geometry("560x780")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.withdraw()            # stay hidden until the sign-in and light-picking popups are done

        top = ttk.Frame(root, padding=(12, 12, 12, 0))
        top.pack(fill="x")
        nb = ttk.Notebook(top)
        nb.pack(fill="x")

        def tab(name):
            f = ttk.Frame(nb, padding=10)
            f.columnconfigure(1, weight=1)
            nb.add(f, text=name)
            return f

        def slider(parent, row, label, key, lo, hi):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
            sc = ttk.Scale(parent, from_=lo, to=hi, value=self.params[key],
                           command=lambda v, k=key: self.on_slider(k, v))
            sc.grid(row=row, column=1, sticky="ew", pady=3)
            self.scales[key] = sc

        # ---- Connection tab ----
        t1 = tab("Connection")
        ttk.Label(t1, text="Account").grid(row=0, column=0, sticky="w", pady=3)
        acc = ttk.Frame(t1)
        acc.grid(row=0, column=1, sticky="ew", pady=3)
        self.acc_label = ttk.Label(acc, text="Not signed in")
        self.acc_label.pack(side="left")
        self.acct_btn = ttk.Button(acc, text="Change account", command=self.change_account)
        self.acct_btn.pack(side="right")

        ttk.Label(t1, text="Lights").grid(row=1, column=0, sticky="nw", pady=3)
        lt = ttk.Frame(t1)
        lt.grid(row=1, column=1, sticky="ew", pady=3)
        self.lights_label = ttk.Label(lt, text="None chosen yet", wraplength=330, justify="left")
        self.lights_label.pack(side="top", anchor="w")
        self.choose_btn = ttk.Button(lt, text="Choose lights...", command=self.pick_lights)
        self.choose_btn.pack(side="top", anchor="w", pady=(6, 0))

        ttk.Label(t1, text="Monitor").grid(row=2, column=0, sticky="w", pady=3)
        names = self.monitor_names()
        self.monitor = ttk.Combobox(t1, state="readonly", values=names)
        self.monitor.grid(row=2, column=1, sticky="ew", pady=3)
        idx = st["monitor"]
        self.monitor.current(idx if 0 <= idx < len(names) else (1 if len(names) > 1 else 0))

        # ---- Colours tab ----
        t2 = tab("Colours")
        ttk.Label(t2, text="Preset").grid(row=0, column=0, sticky="w", pady=3)
        self.preset = ttk.Combobox(t2, state="readonly", values=list(PRESETS) + ["Custom"])
        self.preset.grid(row=0, column=1, sticky="ew", pady=3)
        self.preset.set(st["preset"] if st["preset"] in list(PRESETS) + ["Custom"] else "Custom")
        self.preset.bind("<<ComboboxSelected>>", self.on_preset)

        slider(t2, 1, "Brightness", "brightness", 0.2, 1.5)
        slider(t2, 2, "Max brightness %", "maxb", 5, 100)
        ttk.Label(t2, text="(caps the light, handy at night)", foreground="gray").grid(row=3, column=1, sticky="w")
        slider(t2, 4, "Colour boost", "boost", 1.0, 2.0)
        slider(t2, 5, "Smoothing", "smoothing", 0.0, 0.95)
        ttk.Label(t2, text="(left = snappier, right = smoother fades)", foreground="gray").grid(row=6, column=1, sticky="w")

        ttk.Label(t2, text="Colour from").grid(row=7, column=0, sticky="w", pady=3)
        self.source = ttk.Combobox(t2, state="readonly", values=SOURCES)
        self.source.grid(row=7, column=1, sticky="ew", pady=3)
        self.source.set(self.params["source"])
        self.source.bind("<<ComboboxSelected>>", lambda e: self.params.__setitem__("source", self.source.get()))

        self.bars_var = tk.BooleanVar(value=self.params["bars"])
        ttk.Checkbutton(t2, text="Ignore black bars (movies / YouTube)", variable=self.bars_var,
                        command=lambda: self.params.__setitem__("bars", bool(self.bars_var.get()))
                        ).grid(row=8, column=0, columnspan=2, sticky="w", pady=3)

        # ---- Extras tab ----
        t3 = tab("Extras")
        self.ai_var = tk.BooleanVar(value=bool(st["use_ai"]))
        self.ai_chk = ttk.Checkbutton(t3, text="AI scene recognition (richer, more accurate colours)",
                                      variable=self.ai_var, command=self.on_ai_toggle)
        self.ai_chk.grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(t3, text="Anthropic API key").grid(row=1, column=0, sticky="w", pady=3)
        self.api_key = ttk.Entry(t3, show="*")
        self.api_key.insert(0, st["api_key"])
        self.api_key.grid(row=1, column=1, sticky="ew", pady=3)

        self.audio_var = tk.BooleanVar(value=bool(st["use_audio"]))
        self.audio_chk = ttk.Checkbutton(t3, text="Sync with sound (predicts the beat and pulses)",
                                         variable=self.audio_var)
        self.audio_chk.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        slider(t3, 3, "Pulse intensity", "pulse", 0.0, 1.0)
        ttk.Label(t3, text="(0 = no pulsing, 1 = dips dark between beats)", foreground="gray").grid(row=4, column=1, sticky="w")

        ttk.Separator(t3).grid(row=5, column=0, columnspan=2, sticky="ew", pady=8)
        ttk.Label(t3, text="When I press Stop").grid(row=6, column=0, sticky="w", pady=3)
        self.on_stop = ttk.Combobox(t3, state="readonly", values=STOP_OPTIONS)
        self.on_stop.grid(row=6, column=1, sticky="ew", pady=3)
        self.on_stop.set(self.params["on_stop"])
        self.on_stop.bind("<<ComboboxSelected>>", lambda e: self.params.__setitem__("on_stop", self.on_stop.get()))

        self.auto_var = tk.BooleanVar(value=bool(st["autostart"]))
        ttk.Checkbutton(t3, text="Start syncing automatically when the app opens", variable=self.auto_var
                        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=3)
        self.min_var = tk.BooleanVar(value=bool(st["minimise"]))
        ttk.Checkbutton(t3, text="Minimise the window when I press Start", variable=self.min_var
                        ).grid(row=8, column=0, columnspan=2, sticky="w", pady=3)
        self.skip_var = tk.BooleanVar(value=bool(st["skip_picker"]))
        ttk.Checkbutton(t3, text="Skip the 'choose lights' popup on start (use my last lights)",
                        variable=self.skip_var).grid(row=9, column=0, columnspan=2, sticky="w", pady=3)

        # ---- always-visible bottom part ----
        bottom = ttk.Frame(root, padding=12)
        bottom.pack(fill="both", expand=True)
        bottom.columnconfigure(0, weight=1)

        btns = ttk.Frame(bottom)
        btns.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        btns.columnconfigure((0, 1), weight=1)
        self.test_btn = ttk.Button(btns, text="Test connection", command=self.test)
        self.test_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.start_btn = ttk.Button(btns, text="Start", command=self.toggle)
        self.start_btn.grid(row=0, column=1, sticky="ew", padx=(4, 0))

        row = ttk.Frame(bottom)
        row.grid(row=1, column=0, sticky="ew")
        ttk.Label(row, text="Current colour:").pack(side="left")
        self.canvas = tk.Canvas(row, width=60, height=20, highlightthickness=1, highlightbackground="gray")
        self.canvas.pack(side="left", padx=8)
        self.swatch = self.canvas.create_rectangle(0, 0, 60, 20, fill="#000000", width=0)
        self.rate = ttk.Label(row, text="Updates/sec: -")
        self.rate.pack(side="right")

        self.ai_label = ttk.Label(bottom, text="AI sees: -", foreground="gray")
        self.ai_label.grid(row=2, column=0, sticky="w", pady=(6, 0))

        ttk.Label(bottom, text="Log / errors").grid(row=3, column=0, sticky="w", pady=(8, 2))
        self.logbox = tk.Text(bottom, height=10, wrap="word", state="disabled")
        self.logbox.grid(row=4, column=0, sticky="nsew")
        self.logbox.tag_config("error", foreground="#c00000")
        bottom.rowconfigure(4, weight=1)

        self._applying = False
        self.poll()
        self.update_rate()
        self.root.after(100, self.startup)

    # ---- start-up flow: sign in -> choose lights -> main window ----
    def startup(self):
        if not (self.creds["email"] and self.creds["password"]):
            if not self.ask_login(quit_label="Quit"):
                self.root.destroy()
                return
        if not (self.settings.get("skip_picker") and self.lights):
            self.choose_lights()
        self.refresh_labels()
        self.root.deiconify()
        self.log("Ready. Click 'Test connection' or 'Start'.")
        if self.auto_var.get() and self.lights:
            self.root.after(1200, self.autostart)

    def refresh_labels(self):
        self.acc_label.config(text=self.creds["email"] or "Not signed in")
        if self.lights:
            self.lights_label.config(text="\n".join(
                f"{l.get('name') or l['model']}  ({l['model']})  {l['ip']}" for l in self.lights))
        else:
            self.lights_label.config(text="None chosen yet")

    def change_account(self):
        if self.ask_login(quit_label="Cancel"):
            self.refresh_labels()
            if self.choose_lights():
                self.refresh_labels()

    def pick_lights(self):
        if self.choose_lights():
            self.refresh_labels()

    # ---- popup 1: sign in ----
    def ask_login(self, quit_label="Quit"):
        dlg = tk.Toplevel(self.root)
        dlg.title("Sign in to Tapo")
        dlg.resizable(False, False)
        result = {"ok": False}

        f = ttk.Frame(dlg, padding=18)
        f.pack()
        ttk.Label(f, text="Sign in with your Tapo account", font=BOLD).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text="Use the same email and password as in the Tapo app.\n"
                          "They're only used from this PC to control your lights.",
                  foreground="gray", justify="left").grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 10))
        ttk.Label(f, text="Email").grid(row=2, column=0, sticky="w", pady=3)
        email = ttk.Entry(f, width=34)
        email.grid(row=2, column=1, pady=3)
        email.insert(0, self.creds["email"])
        ttk.Label(f, text="Password").grid(row=3, column=0, sticky="w", pady=3)
        pw = ttk.Entry(f, width=34, show="*")
        pw.grid(row=3, column=1, pady=3)
        pw.insert(0, self.creds["password"])

        show_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Show password", variable=show_var,
                        command=lambda: pw.config(show="" if show_var.get() else "*")
                        ).grid(row=4, column=1, sticky="w")
        remember_var = tk.BooleanVar(value=bool(self.settings.get("remember")))
        ttk.Checkbutton(f, text="Remember me on this PC (saves the login in a file here)",
                        variable=remember_var).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        err = ttk.Label(f, text="", foreground="#c00000")
        err.grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))

        def go(_event=None):
            e, p = email.get().strip(), pw.get()
            if "@" not in e or not p:
                err.config(text="Enter the email and password of your Tapo account.")
                return
            self.creds = {"email": e, "password": p}
            self.settings["remember"] = bool(remember_var.get())
            result["ok"] = True
            dlg.destroy()

        btns = ttk.Frame(f)
        btns.grid(row=7, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(btns, text=quit_label, command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Continue", command=go).pack(side="right")
        dlg.bind("<Return>", go)
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)

        dlg.lift()
        dlg.focus_force()
        (email if not self.creds["email"] else pw).focus_set()
        try:
            dlg.wait_visibility()
            dlg.grab_set()
        except tk.TclError:
            pass
        self.root.wait_window(dlg)
        return result["ok"]

    # ---- popup 2: choose which (compatible) lights to use ----
    def choose_lights(self):
        if not (self.creds["email"] and self.creds["password"]):
            if not self.ask_login(quit_label="Cancel"):
                return False
        email, password = self.creds["email"], self.creds["password"]

        dlg = tk.Toplevel(self.root)
        dlg.title("Choose your lights")
        dlg.geometry("500x500")
        dlg.minsize(440, 400)
        result = {"ok": False}
        pq = queue.Queue()
        scanned = {"done": False}
        rows = {}   # ip -> {"light": dict, "var": BooleanVar, "seen": bool}
        for light in self.lights:
            rows[light["ip"]] = {"light": dict(light), "var": tk.BooleanVar(value=True), "seen": False}

        head = ttk.Frame(dlg, padding=(14, 14, 14, 6))
        head.pack(fill="x")
        ttk.Label(head, text="Which lights should follow your screen?", font=BOLD).pack(anchor="w")
        ttk.Label(head, text="Only compatible Tapo colour lights are shown.", foreground="gray").pack(anchor="w")
        status = ttk.Label(head, text="Scanning your network...", foreground="gray")
        status.pack(anchor="w", pady=(6, 0))

        listf = ttk.Frame(dlg, padding=(14, 0))
        listf.pack(fill="both", expand=True)
        err = ttk.Label(dlg, text="", foreground="#c00000", wraplength=450, justify="left")
        err.pack(anchor="w", padx=14)

        manual = ttk.Frame(dlg, padding=(14, 6))
        manual.pack(fill="x")
        ttk.Label(manual, text="Not listed? Add by IP:").pack(side="left")
        ip_entry = ttk.Entry(manual, width=16)
        ip_entry.pack(side="left", padx=6)
        add_btn = ttk.Button(manual, text="Add")
        add_btn.pack(side="left")

        skip_var = tk.BooleanVar(value=bool(self.settings.get("skip_picker")))
        ttk.Checkbutton(dlg, text="Don't show this window next time (use these lights)",
                        variable=skip_var).pack(anchor="w", padx=14)

        foot = ttk.Frame(dlg, padding=14)
        foot.pack(fill="x")
        rescan_btn = ttk.Button(foot, text="Rescan")
        rescan_btn.pack(side="left")
        use_btn = ttk.Button(foot, text="Use selected lights")
        use_btn.pack(side="right")
        ttk.Button(foot, text="Cancel", command=dlg.destroy).pack(side="right", padx=6)

        def render():
            for w in listf.winfo_children():
                w.destroy()
            if not rows:
                ttk.Label(listf, text="No compatible lights found yet.", foreground="gray").pack(anchor="w", pady=8)
                return
            for ip in sorted(rows, key=ip_sort_key):
                r = rows[ip]
                l = r["light"]
                note = "  (not seen in this scan)" if scanned["done"] and not r["seen"] else ""
                ttk.Checkbutton(listf, text=f"{l.get('name') or l['model']}  -  {l['model']}  -  {ip}{note}",
                                variable=r["var"]).pack(anchor="w", pady=2)

        def start_scan():
            scanned["done"] = False
            rescan_btn.config(state="disabled")
            err.config(text="")
            status.config(text="Scanning your network...")

            def run():
                try:
                    found = asyncio.run(discover_lights(email, password, self.log,
                                                        lambda t: pq.put(("status", t))))
                    pq.put(("scan", found))
                except Exception as exc:
                    pq.put(("error", f"Scan failed: {exc}"))

            threading.Thread(target=run, daemon=True).start()

        def add_ip():
            ip = ip_entry.get().strip()
            if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
                err.config(text="That doesn't look like an IP address (for example 192.168.1.50).")
                return
            err.config(text="")
            add_btn.config(state="disabled")
            status.config(text=f"Checking {ip}...")

            def run():
                async def go():
                    return await identify(ApiClient(email, password), ip)
                try:
                    pq.put(("manual", (ip, asyncio.run(go()))))
                except Exception as exc:
                    pq.put(("error", str(exc)))

            threading.Thread(target=run, daemon=True).start()

        def use():
            chosen = [dict(r["light"]) for r in rows.values() if r["var"].get()]
            if not chosen:
                err.config(text="Tick at least one light.")
                return
            self.lights = sorted(chosen, key=lambda l: ip_sort_key(l["ip"]))
            self.settings["devices"] = self.lights
            self.settings["skip_picker"] = bool(skip_var.get())
            self.skip_var.set(bool(skip_var.get()))
            result["ok"] = True
            dlg.destroy()

        add_btn.config(command=add_ip)
        rescan_btn.config(command=start_scan)
        use_btn.config(command=use)

        def drain():
            if not dlg.winfo_exists():
                return
            try:
                while True:
                    kind, val = pq.get_nowait()
                    if kind == "status":
                        status.config(text=val)
                    elif kind == "scan":
                        found, _hidden = val
                        scanned["done"] = True
                        for l in found:
                            if l["ip"] in rows:
                                rows[l["ip"]]["light"] = l
                                rows[l["ip"]]["seen"] = True
                            else:
                                rows[l["ip"]] = {"light": l, "var": tk.BooleanVar(value=True), "seen": True}
                        if found:
                            status.config(text=f"Found {len(found)} compatible light(s).")
                        else:
                            status.config(text="No compatible lights found. Check your login, "
                                               "or add one by IP below.")
                        rescan_btn.config(state="normal")
                        render()
                    elif kind == "manual":
                        ip, res = val
                        add_btn.config(state="normal")
                        status.config(text="")
                        if res is None:
                            err.config(text=f"Couldn't connect to {ip}. Check the IP and your Tapo login.")
                        elif not handler_for(res[0]):
                            err.config(text=f"{ip} is a {res[0] or 'device'}, which isn't a compatible colour light.")
                        else:
                            rows[ip] = {"light": {"ip": ip, "model": res[0], "name": res[1] or res[0]},
                                        "var": tk.BooleanVar(value=True), "seen": True}
                            ip_entry.delete(0, "end")
                            err.config(text="")
                            status.config(text=f"Added {ip}.")
                            render()
                    elif kind == "error":
                        err.config(text=val)
                        status.config(text="")
                        add_btn.config(state="normal")
                        rescan_btn.config(state="normal")
            except queue.Empty:
                pass
            dlg.after(100, drain)

        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        render()
        start_scan()
        drain()
        dlg.lift()
        dlg.focus_force()
        try:
            dlg.wait_visibility()
            dlg.grab_set()
        except tk.TclError:
            pass
        self.root.wait_window(dlg)
        return result["ok"]

    # ---- helpers ----
    def monitor_names(self):
        names = []
        with mss.mss() as sct:
            for i, m in enumerate(sct.monitors):
                label = "All monitors" if i == 0 else f"Monitor {i}"
                names.append(f"{label} ({m['width']}x{m['height']})")
        return names

    def log(self, msg):
        self.q.put(("log", msg))

    def on_slider(self, key, value):
        self.params[key] = float(value)
        if not self._applying:
            self.preset.set("Custom")

    def on_preset(self, _event=None):
        vals = PRESETS.get(self.preset.get())
        if not vals:
            return
        self._applying = True
        for k, v in vals.items():
            self.params[k] = v
            self.scales[k].set(v)
        self._applying = False

    def on_ai_toggle(self):
        if self.ai_var.get():
            self.log("AI mode sends a small screenshot of the selected monitor to Anthropic about every "
                     f"{AI_INTERVAL} s while running. Don't use it with private content on screen.")

    def save_settings(self):
        s = self.settings
        remember = bool(s.get("remember"))
        s.update({
            "email": self.creds["email"] if remember else "",
            "password": self.creds["password"] if remember else "",
            "devices": self.lights, "skip_picker": bool(self.skip_var.get()),
            "monitor": self.monitor.current(),
            "use_ai": bool(self.ai_var.get()), "use_audio": bool(self.audio_var.get()),
            "api_key": self.api_key.get().strip(), "autostart": bool(self.auto_var.get()),
            "minimise": bool(self.min_var.get()), "preset": self.preset.get(),
            "source": self.params["source"], "ignore_bars": self.params["bars"],
            "on_stop": self.params["on_stop"],
        })
        s.update({k: self.params[k] for k in ("brightness", "boost", "smoothing", "pulse", "maxb")})
        data = {k: s.get(k, DEFAULTS[k]) for k in DEFAULTS}    # drops any old/stale keys
        try:
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception:
            pass

    def read_config(self):
        if not (self.creds["email"] and self.creds["password"]):
            self.log("ERROR: sign in first (Connection tab > Change account).")
            return None
        if not self.lights:
            self.log("ERROR: choose your lights first (Connection tab > Choose lights...).")
            return None
        cfg = {
            "email": self.creds["email"],
            "password": self.creds["password"],
            "lights": [dict(l) for l in self.lights],
            "monitor": self.monitor.current(),
            "ai": bool(self.ai_var.get()),
            "api_key": self.api_key.get().strip(),
            "audio": bool(self.audio_var.get()),
        }
        if cfg["ai"] and not cfg["api_key"]:
            self.log("ERROR: AI scene recognition needs an Anthropic API key (or untick it).")
            return None
        self.save_settings()
        return cfg

    def set_busy(self, running):
        self.start_btn.config(text="Stop" if running else "Start")
        state = "disabled" if running else "normal"
        for w in (self.test_btn, self.ai_chk, self.audio_chk, self.api_key, self.choose_btn, self.acct_btn):
            w.config(state=state)

    # ---- actions ----
    def test(self):
        cfg = self.read_config()
        if not cfg:
            return
        self.test_btn.config(state="disabled")
        self.log("Testing connection...")

        def run():
            try:
                devices = asyncio.run(test_connection(cfg["email"], cfg["password"], cfg["lights"], self.log))
                if devices:
                    self.log(f"Test OK: {len(devices)} of {len(cfg['lights'])} light(s) reachable.")
            except Exception as exc:
                self.log(f"ERROR: {exc}")
            self.q.put(("test_done", None))

        threading.Thread(target=run, daemon=True).start()

    def autostart(self):
        if not (self.thread and self.thread.is_alive()):
            self.log("Auto-starting...")
            self.toggle()

    def toggle(self):
        if self.thread and self.thread.is_alive():
            self.stop.set()
            self.start_btn.config(state="disabled")
            self.log("Stopping...")
            return
        cfg = self.read_config()
        if not cfg:
            return
        self.stop.clear()
        self.set_busy(True)
        self.log("Starting...")

        def run():
            try:
                asyncio.run(sync_loop(cfg, self.params, self.shared, self.log,
                                      lambda c: self.q.put(("colour", c)),
                                      lambda t: self.q.put(("ai", t)), self.stop))
            except Exception as exc:
                self.log(f"ERROR: {exc}")
            self.log("Stopped.")
            self.q.put(("done", None))

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        if self.min_var.get():
            self.root.iconify()

    def update_rate(self):
        running = self.thread is not None and self.thread.is_alive() and not self.stop.is_set()
        sent = self.shared["sent"]
        if running:
            self.rate.config(text=f"Updates/sec: {max(0, sent - self.last_sent)}")
        else:
            self.rate.config(text="Updates/sec: -")
        self.last_sent = sent
        self.root.after(1000, self.update_rate)

    def poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    stamp = datetime.now().strftime("%H:%M:%S")
                    self.logbox.config(state="normal")
                    tag = "error" if "ERROR" in val else ""
                    self.logbox.insert("end", f"[{stamp}] {val}\n", tag)
                    self.logbox.see("end")
                    self.logbox.config(state="disabled")
                elif kind == "colour":
                    self.canvas.itemconfig(self.swatch, fill=val)
                elif kind == "ai":
                    self.ai_label.config(text=f"AI sees: {val}")
                elif kind == "done":
                    self.set_busy(False)
                    self.start_btn.config(state="normal")
                    self.ai_label.config(text="AI sees: -")
                elif kind == "test_done":
                    self.test_btn.config(state="normal")
        except queue.Empty:
            pass
        self.root.after(50, self.poll)

    def on_close(self):
        self.save_settings()
        self.stop.set()
        # give the sync thread a moment to put the lights back if asked to
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=8)
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
