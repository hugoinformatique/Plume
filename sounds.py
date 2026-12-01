"""Plume's sound cues, synthesised at the output device's own sample rate.

Four cues: ``start`` (listening begins), ``stop`` (listening ends), ``done``
(text pasted or copied) and ``empty`` (nothing was heard). Each is built from
scratch with numpy, so there is no sample file to license or ship, and no
resampling to roughen it: the cue is computed at whatever rate the sound card
runs.

What makes them more than beeps:

- **Glass timbre.** Slightly detuned partials with a brief upward glide on the
  attack, decaying exponentially -- struck glass, not an oscillator.
- **Breath.** A band of filtered noise that swells in on ``start`` and exhales
  on ``stop``, the gesture of drawing breath before speaking.
- **Space.** Each layer is placed around the head with an interaural time
  difference (up to ~0.6 ms), a level difference and a softer far ear (head
  shadow), and moves while it plays: ``start`` arrives from the left and
  settles in front, ``stop`` drifts away to the right. Headphones show it
  best; speakers still get a wide stereo image.
- **Room.** A short synthetic stereo reverb, decorrelated per ear and darker
  as it decays, gives the tail air without washing out.

Pure functions, no audio device needed: unit-testable, and
``python sounds.py out_dir`` writes the cues as WAV files for listening.
"""

from __future__ import annotations

import math

import numpy as np

CUES = ("start", "stop", "done", "empty")

_cache: dict = {}


# --- building blocks ---------------------------------------------------------
def _t(seconds: float, rate: int) -> np.ndarray:
    return np.arange(int(seconds * rate), dtype=np.float64) / rate


def _glide(f0: float, f1: float, t: np.ndarray, tau: float) -> np.ndarray:
    """Frequency gliding from f0 to f1 with time constant tau."""
    return f1 + (f0 - f1) * np.exp(-t / max(tau, 1e-4))


def _osc(freq: np.ndarray | float, t: np.ndarray, rate: int, phase: float = 0.0) -> np.ndarray:
    """Sine whose frequency may vary per sample (phase-continuous)."""
    f = np.broadcast_to(np.asarray(freq, dtype=np.float64), t.shape)
    return np.sin(2 * np.pi * np.cumsum(f) / rate + phase)


def _env(t: np.ndarray, attack: float, tau: float) -> np.ndarray:
    """Smooth attack (raised cosine) into an exponential decay."""
    a = np.clip(t / max(attack, 1e-4), 0.0, 1.0)
    rise = 0.5 - 0.5 * np.cos(np.pi * a)
    return rise * np.exp(-np.maximum(t - attack, 0.0) / tau)


def _band(noise: np.ndarray, rate: int, lo: float, hi: float) -> np.ndarray:
    """Band-limit noise in the frequency domain (soft-edged band)."""
    spec = np.fft.rfft(noise)
    f = np.fft.rfftfreq(len(noise), 1.0 / rate)
    centre, width = math.sqrt(lo * hi), math.log(hi / lo) / 2
    shape = np.exp(-((np.log(np.maximum(f, 1.0) / centre)) / max(width, 1e-3)) ** 2)
    return np.fft.irfft(spec * shape, n=len(noise))


def _lowpass(x: np.ndarray, rate: int, cutoff: float) -> np.ndarray:
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1.0 / rate)
    return np.fft.irfft(spec / np.sqrt(1.0 + (f / cutoff) ** 4), n=len(x))


def _glass(freq: float, t: np.ndarray, rate: int, tau: float, *, glide_from: float = 0.0,
           bright: float = 1.0, attack: float = 0.004) -> np.ndarray:
    """A struck-glass note: two detuned voices, a few soft inharmonic partials."""
    out = np.zeros_like(t)
    f_main = _glide(freq * 2 ** (glide_from / 12.0), freq, t, 0.035)
    for detune, amp in ((-3.0, 0.5), (3.0, 0.5)):
        out += amp * _osc(f_main * 2 ** (detune / 1200.0), t, rate)
    for ratio, amp, decay in ((2.0, 0.16, 0.55), (3.02, 0.06 * bright, 0.35), (4.17, 0.03 * bright, 0.25)):
        out += amp * _osc(f_main * ratio, t, rate) * np.exp(-t / (tau * decay))
    return out * _env(t, attack, tau)


def _fm_bell(freq: float, t: np.ndarray, rate: int, tau: float, ratio: float = 1.4,
             index: float = 2.2) -> np.ndarray:
    """Bright crystalline attack that mellows: FM index decays fast."""
    idx = index * np.exp(-t / 0.06)
    mod = idx * np.sin(2 * np.pi * freq * ratio * t)
    return np.sin(2 * np.pi * freq * t + mod) * _env(t, 0.002, tau)


# --- space -------------------------------------------------------------------
_ITD_MAX = 0.00062     # seconds, roughly ear to ear around a head


def _place(mono: np.ndarray, rate: int, az_from: float, az_to: float,
           move: float = 0.25) -> np.ndarray:
    """Binaural-style placement: azimuth in degrees (-90 left .. +90 right),
    eased from `az_from` to `az_to` over `move` seconds.

    Interaural time difference (fractional delay on the far ear), constant-
    power level difference, and a gentle head-shadow low-pass on the far ear.
    """
    n = len(mono)
    t = np.arange(n) / rate
    k = np.clip(t / max(move, 1e-3), 0.0, 1.0)
    k = k * k * (3 - 2 * k)
    az = np.radians(az_from + (az_to - az_from) * k)
    s = np.sin(az)                                    # -1 left .. +1 right
    shadow = _lowpass(mono, rate, 2400.0)
    idx = np.arange(n, dtype=np.float64)
    itd = _ITD_MAX * rate * np.abs(s)
    delayed = np.interp(idx - itd, idx, mono, left=0.0)
    delayed_shadow = np.interp(idx - itd, idx, shadow, left=0.0)
    far = delayed * (1 - 0.45 * np.abs(s)) + delayed_shadow * (0.45 * np.abs(s))
    pan = (s + 1) * np.pi / 4                         # constant power
    gl, gr = np.cos(pan) * math.sqrt(2) * 0.75, np.sin(pan) * math.sqrt(2) * 0.75
    left = np.where(s <= 0, mono, far) * gl
    right = np.where(s >= 0, mono, far) * gr
    return np.stack([left, right], axis=1)


def _room(stereo: np.ndarray, rate: int, wet: float, length: float = 0.55,
          seed: int = 7) -> np.ndarray:
    """Short stereo reverb from a synthetic impulse response: a few early
    reflections, then decorrelated noise per ear, decaying and darkening."""
    # The dry layers are cut at a fixed length while still ringing; without a
    # fade there, the cut is a broadband click (visible as a vertical bar on
    # a spectrogram) and the reverb repeats it.
    stereo = stereo.copy()
    fade = min(len(stereo), int(0.06 * rate))
    stereo[len(stereo) - fade:] *= (np.cos(np.linspace(0, np.pi / 2, fade)) ** 2)[:, None]
    rng = np.random.default_rng(seed)
    n_ir = int(length * rate)
    t = np.arange(n_ir) / rate
    out = np.zeros((len(stereo) + n_ir, 2))
    for ch in range(2):
        tail = rng.standard_normal(n_ir) * np.exp(-t / (length * 0.28))
        dark = _lowpass(tail, rate, 3200.0)
        ir = (tail * np.exp(-t / 0.05) + dark * (1 - np.exp(-t / 0.05))) * 0.012
        ir[: int(0.006 * rate)] = 0.0                 # pre-delay
        for ms, g in ((11, 0.35), (17, 0.25), (23, 0.18), (31, 0.12)):
            i = int((ms + 2.3 * ch) * rate / 1000)
            if i < n_ir:
                ir[i] += g          # same polarity both ears: safe when summed to mono
        size = len(stereo) + n_ir
        nfft = 1 << (size - 1).bit_length()
        conv = np.fft.irfft(np.fft.rfft(stereo[:, ch], nfft) * np.fft.rfft(ir, nfft), nfft)[:size]
        out[:, ch] = conv
    dry = np.zeros_like(out)
    dry[: len(stereo)] = stereo
    return dry * (1 - wet * 0.5) + out * wet


def _finish(stereo: np.ndarray, rate: int, peak: float) -> np.ndarray:
    """Gentle fade at both ends, DC removed, peak-normalised."""
    stereo = stereo - stereo.mean(axis=0, keepdims=True)
    n = len(stereo)
    fade_in, fade_out = min(n, int(0.002 * rate)), min(n, int(0.04 * rate))
    stereo[:fade_in] *= np.linspace(0.0, 1.0, fade_in)[:, None]
    stereo[n - fade_out:] *= np.cos(np.linspace(0, np.pi / 2, fade_out))[:, None] ** 2
    top = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (peak / top)).astype(np.float32)


# --- the cues ----------------------------------------------------------------
def _start(rate: int) -> np.ndarray:
    """Breath in, then a rising fifth in glass, arriving from the left."""
    dur = 0.62
    t = _t(dur, rate)
    rng = np.random.default_rng(1)
    breath = _band(rng.standard_normal(len(t)), rate, 2200, 7500)
    swell = np.clip(t / 0.11, 0, 1) ** 2 * np.exp(-np.maximum(t - 0.11, 0) / 0.07)
    breath = breath / (np.max(np.abs(breath)) or 1) * swell * 0.13

    def at(onset: float, sig_fn) -> np.ndarray:
        x = np.zeros_like(t)
        i = int(onset * rate)
        x[i:] = sig_fn(t[: len(t) - i])
        return x

    low = at(0.020, lambda tt: _glass(783.99, tt, rate, 0.16, glide_from=-1.5))   # G5
    high = at(0.085, lambda tt: _glass(1174.66, tt, rate, 0.22, glide_from=-1.0))  # D6
    body = at(0.020, lambda tt: np.sin(2 * np.pi * 392.0 * tt) * _env(tt, 0.006, 0.05)) * 0.18
    mix = (_place(breath, rate, -70, -10, 0.16)
           + _place(low + body, rate, -40, -12, 0.12) * 0.9
           + _place(high, rate, -5, 18, 0.2) * 0.75)
    return _finish(_room(mix, rate, wet=0.22, length=0.45), rate, peak=0.32)


def _stop(rate: int) -> np.ndarray:
    """The same glass falling a fifth, with a breath out drifting right."""
    dur = 0.58
    t = _t(dur, rate)
    rng = np.random.default_rng(2)
    breath = _band(rng.standard_normal(len(t)), rate, 1500, 5200)
    exhale = np.clip(t / 0.012, 0, 1) * np.exp(-t / 0.09)
    breath = breath / (np.max(np.abs(breath)) or 1) * exhale * 0.10

    def at(onset: float, sig_fn) -> np.ndarray:
        x = np.zeros_like(t)
        i = int(onset * rate)
        x[i:] = sig_fn(t[: len(t) - i])
        return x

    high = at(0.0, lambda tt: _glass(1174.66, tt, rate, 0.12, glide_from=0.6, bright=0.7))
    low = at(0.070, lambda tt: _glass(783.99, tt, rate, 0.18, glide_from=0.4, bright=0.6))
    mix = (_place(high, rate, 10, 25, 0.15) * 0.8
           + _place(low, rate, 15, 55, 0.3)
           + _place(breath, rate, 0, 70, 0.3))
    return _finish(_room(mix, rate, wet=0.2, length=0.45, seed=9), rate, peak=0.27)


def _done(rate: int) -> np.ndarray:
    """A droplet landing: a quick upward 'bloop', then a crystal pair that
    opens out to both sides."""
    dur = 0.75
    t = _t(dur, rate)

    def at(onset: float, sig_fn) -> np.ndarray:
        x = np.zeros_like(t)
        i = int(onset * rate)
        x[i:] = sig_fn(t[: len(t) - i])
        return x

    drop_f = _glide(720.0, 1320.0, t, 0.012)
    drop = _osc(drop_f, t, rate) * _env(t, 0.002, 0.03) * 0.55
    bell_a = at(0.018, lambda tt: _fm_bell(1760.0, tt, rate, 0.26))            # A6
    bell_e = at(0.050, lambda tt: _fm_bell(2637.0, tt, rate, 0.20, ratio=2.01, index=1.2)) * 0.45  # E7
    warm = at(0.018, lambda tt: _glass(880.0, tt, rate, 0.2, bright=0.3)) * 0.35
    mix = (_place(drop, rate, 0, 0)
           + _place(bell_a + warm, rate, -6, -22, 0.25)
           + _place(bell_e, rate, 6, 26, 0.25))
    return _finish(_room(mix, rate, wet=0.3, length=0.6, seed=11), rate, peak=0.30)


def _empty(rate: int) -> np.ndarray:
    """Two soft, muted notes stepping down: nothing to paste."""
    dur = 0.50
    t = _t(dur, rate)

    def at(onset: float, sig_fn) -> np.ndarray:
        x = np.zeros_like(t)
        i = int(onset * rate)
        x[i:] = sig_fn(t[: len(t) - i])
        return x

    a = at(0.0, lambda tt: _glass(659.25, tt, rate, 0.08, bright=0.2))
    b = at(0.11, lambda tt: _glass(523.25, tt, rate, 0.11, bright=0.2))
    mono = _lowpass(a + b, rate, 1800.0)
    return _finish(_room(_place(mono, rate, 0, 0), rate, wet=0.15, length=0.35, seed=5), rate, peak=0.2)


_BUILDERS = {"start": _start, "stop": _stop, "done": _done, "empty": _empty}


def cue(kind: str, rate: int = 48000) -> np.ndarray:
    """The cue `kind` as float32 stereo, shape (frames, 2), at `rate` Hz."""
    if kind not in _BUILDERS:
        raise ValueError(f"unknown cue {kind!r}")
    rate = int(rate) if rate else 48000
    key = (kind, rate)
    if key not in _cache:
        _cache[key] = _BUILDERS[kind](rate)
    return _cache[key]


def write_wav(path: str, data: np.ndarray, rate: int) -> None:
    """16-bit PCM WAV with TPDF dither (for listening outside the app)."""
    import wave

    rng = np.random.default_rng(0)
    dither = (rng.random(data.shape) - rng.random(data.shape)) / 32768.0
    pcm = np.clip((data + dither) * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(data.shape[1])
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())


if __name__ == "__main__":
    import os
    import sys

    out_dir = sys.argv[1] if len(sys.argv) > 1 else "."
    os.makedirs(out_dir, exist_ok=True)
    for name in CUES:
        target = os.path.join(out_dir, f"plume-{name}.wav")
        write_wav(target, cue(name, 48000), 48000)
        print(f"wrote {target}")
