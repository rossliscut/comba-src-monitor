#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate 16 kHz / mono / 16-bit PCM WAV files for SRC audio upload.

Runtime of comba_src_monitor.py does not need this script or any third-party
package. Generation prefers edge-tts + ffmpeg, then falls back to other
Chinese-capable TTS tools available on the build host.
"""
from __future__ import print_function

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import wave


DEFAULT_TEXT = u"读码成功"
DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
TARGET_RATE = 16000
TARGET_CHANNELS = 1
TARGET_SAMPWIDTH = 2


def _which(name):
    return shutil.which(name)


def _run(cmd, timeout=60):
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except TypeError:
        # Python 3.6 communicate() has no timeout argument.
        out, err = proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(
            "command failed (%s): %s\n%s"
            % (proc.returncode, " ".join(cmd), err.decode("utf-8", "replace"))
        )
    return out, err


def _ffmpeg_to_wav(src_path, dst_path):
    ffmpeg = _which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to convert audio to 16 kHz mono PCM WAV")
    _run(
        [
            ffmpeg,
            "-y",
            "-i",
            src_path,
            "-ac",
            str(TARGET_CHANNELS),
            "-ar",
            str(TARGET_RATE),
            "-sample_fmt",
            "s16",
            "-c:a",
            "pcm_s16le",
            dst_path,
        ]
    )


def _try_edge_tts(text, voice, mp3_path):
    edge = _which("edge-tts")
    if edge is None:
        local = os.path.expanduser("~/.local/bin/edge-tts")
        if os.path.isfile(local):
            edge = local
    if edge is None:
        try:
            import edge_tts  # noqa: F401
        except ImportError:
            return False
        cmd = [
            sys.executable,
            "-m",
            "edge_tts",
            "--voice",
            voice,
            "--text",
            text,
            "--write-media",
            mp3_path,
        ]
    else:
        cmd = [edge, "--voice", voice, "--text", text, "--write-media", mp3_path]
    _run(cmd, timeout=90)
    return os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 0


def _try_espeak(text, wav_path):
    for binary in ("espeak-ng", "espeak"):
        exe = _which(binary)
        if not exe:
            continue
        _run([exe, "-v", "zh", "-w", wav_path, text])
        return os.path.isfile(wav_path) and os.path.getsize(wav_path) > 0
    return False


def _try_pico(text, wav_path):
    exe = _which("pico2wave")
    if not exe:
        return False
    _run([exe, "-l", "zh-CN", "-w", wav_path, text])
    return os.path.isfile(wav_path) and os.path.getsize(wav_path) > 0


def verify_wav(path):
    with wave.open(path, "rb") as wf:
        channels = wf.getnchannels()
        rate = wf.getframerate()
        sampwidth = wf.getsampwidth()
        frames = wf.getnframes()
        comptype = wf.getcomptype()
    duration = frames / float(rate) if rate else 0.0
    size = os.path.getsize(path)
    info = {
        "path": path,
        "channels": channels,
        "rate": rate,
        "sampwidth": sampwidth,
        "frames": frames,
        "duration_sec": duration,
        "comptype": comptype,
        "size": size,
    }
    problems = []
    if channels != TARGET_CHANNELS:
        problems.append("channels=%s, expected %s" % (channels, TARGET_CHANNELS))
    if rate != TARGET_RATE:
        problems.append("rate=%s, expected %s" % (rate, TARGET_RATE))
    if sampwidth != TARGET_SAMPWIDTH:
        problems.append("sampwidth=%s, expected %s" % (sampwidth, TARGET_SAMPWIDTH))
    if comptype != "NONE":
        problems.append("comptype=%s, expected NONE (PCM)" % comptype)
    if frames <= 0 or duration < 0.2:
        problems.append("duration too short: %.3fs" % duration)
    if size < 1000:
        problems.append("file too small: %s bytes" % size)
    if problems:
        raise RuntimeError("WAV verification failed: " + "; ".join(problems))
    return info


def generate(text, output, voice):
    output = os.path.abspath(output)
    out_dir = os.path.dirname(output)
    if out_dir and not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    tmpdir = tempfile.mkdtemp(prefix="comba-audio-")
    try:
        mp3_path = os.path.join(tmpdir, "speech.mp3")
        raw_wav = os.path.join(tmpdir, "speech.wav")
        produced = False
        errors = []

        try:
            if _try_edge_tts(text, voice, mp3_path):
                _ffmpeg_to_wav(mp3_path, output)
                produced = True
        except Exception as exc:
            errors.append("edge-tts: %s" % exc)

        if not produced:
            try:
                if _try_espeak(text, raw_wav):
                    _ffmpeg_to_wav(raw_wav, output)
                    produced = True
            except Exception as exc:
                errors.append("espeak: %s" % exc)

        if not produced:
            try:
                if _try_pico(text, raw_wav):
                    _ffmpeg_to_wav(raw_wav, output)
                    produced = True
            except Exception as exc:
                errors.append("pico2wave: %s" % exc)

        if not produced:
            raise RuntimeError(
                "no usable Chinese TTS engine found. Install edge-tts and ffmpeg. "
                + " | ".join(errors)
            )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    info = verify_wav(output)
    return info


def build_parser():
    parser = argparse.ArgumentParser(
        description="Generate SRC-compatible Chinese prompt WAV (16kHz/mono/16-bit PCM)."
    )
    parser.add_argument("--text", default=DEFAULT_TEXT, help="Chinese phrase to speak")
    parser.add_argument(
        "--output",
        default=os.path.join("assets", "qr_read_success.wav"),
        help="output WAV path",
    )
    parser.add_argument("--voice", default=DEFAULT_VOICE, help="edge-tts voice name")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="only verify an existing WAV file",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.verify_only:
        info = verify_wav(args.output)
    else:
        info = generate(args.text, args.output, args.voice)
    print(
        "WAV OK: {path} channels={channels} rate={rate} sampwidth={sampwidth} "
        "duration={duration_sec:.3f}s size={size}".format(**info)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
