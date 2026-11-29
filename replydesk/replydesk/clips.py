"""Ingest, select and export clips from authorized, finished YouTube videos."""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import sys
from bisect import bisect_right
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


@dataclass(frozen=True)
class Source:
    path: Path
    duration: float


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float


@dataclass(frozen=True)
class Clip:
    start: float
    end: float
    reason: str


@dataclass(frozen=True)
class Export:
    path: Path
    start: float
    end: float
    actual_duration: float
    reason: str


def _run(command: list[str]) -> str:
    try:
        return subprocess.run(command, check=True, capture_output=True, encoding="utf-8",
                              errors="replace").stdout
    except FileNotFoundError as exc:
        raise RuntimeError(f"{command[0]} is required on PATH") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(exc.stderr.strip() or f"{command[0]} exited with status {exc.returncode}") from exc


def _probe(path: Path) -> tuple[dict, dict, dict]:
    data = json.loads(_run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path),
    ]))
    video = next((s for s in data["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    if video is None or audio is None:
        raise ValueError("The media must contain both video and audio")
    return data["format"], video, audio


def open_source(path: str | Path) -> Source:
    """Probe a previously ingested local file so an app can resume from its path."""
    path = Path(path).resolve(strict=True)
    container, _, _ = _probe(path)
    duration = float(container.get("duration", "nan"))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("The source must have a measurable, positive duration")
    return Source(path, duration)


def _video_id(url: str) -> str:
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    video_id = ""
    if parsed.scheme in {"https", "http"} and not parsed.username and not parsed.password:
        if parsed.hostname == "youtu.be" and len(parts) == 1:
            video_id = parts[0]
        elif parsed.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
            if parts == ["watch"]:
                video_id = parse_qs(parsed.query).get("v", [""])[0]
            elif len(parts) == 2 and parts[0] in {"shorts", "live", "embed", "v"}:
                video_id = parts[1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Use a URL for one finished YouTube video")
    return video_id


def ingest_source(url: str, source_dir: str | Path, *, cookies_file: str | Path | None = None) -> Source:
    """Download a single video and retain one local A/V file for subsequent cuts."""
    video_id = _video_id(url)
    directory = Path(source_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as staging:
        command = [
            sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--no-simulate",
            "--js-runtimes", "node",
            "--match-filters", "live_status != is_live & live_status != is_upcoming & live_status != post_live",
            "-f", "bv+ba/b", "--merge-output-format", "mkv", "--encoding", "utf-8",
            "--print", "after_move:%(filepath)j", "-P", staging, "-o", "source.%(ext)s",
        ]
        if cookies_file is not None:
            cookies = Path(staging) / "cookies.txt"
            shutil.copyfile(cookies_file, cookies)
            command.extend(["--cookies", str(cookies)])
        output = _run([*command, f"https://www.youtube.com/watch?v={video_id}"]).splitlines()
        if not output:
            raise ValueError("YouTube did not return a finished, downloadable video")
        downloaded = Path(json.loads(output[-1])).resolve(strict=True)
        if downloaded.parent != Path(staging).resolve():
            raise RuntimeError("yt-dlp returned a file outside the download directory")
        source = open_source(downloaded)
        destination = directory / f"{video_id}-{uuid4().hex}{source.path.suffix}"
        source.path.replace(destination)
    return Source(destination, source.duration)


def _seconds(value: str | float) -> float:
    if isinstance(value, str):
        match = re.fullmatch(r"([0-9]+):([0-5][0-9]):([0-5][0-9](?:\.[0-9]{1,6})?)", value.strip())
        if match is None:
            raise ValueError("Use HH:MM:SS[.ffffff] timestamps or numeric seconds")
        hours, minutes, seconds = match.groups()
        value = float(hours) * 3600 + int(minutes) * 60 + float(seconds)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Timestamps must be finite, nonnegative seconds")
    try:
        seconds = float(value)
    except OverflowError as exc:
        raise ValueError("Timestamps must be finite, nonnegative seconds") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Timestamps must be finite, nonnegative seconds")
    return seconds


def select_manual(source: Source, start: str | float, end: str | float) -> Clip:
    start, end = _seconds(start), _seconds(end)
    if end > source.duration or round(start, 6) >= round(end, 6):
        raise ValueError(f"Expected 0 <= start < end <= {source.duration:g} seconds")
    return Clip(round(start, 6), min(round(end, 6), source.duration), "Manually selected range")


def transcribe(source: Source, *, model_size: str = "small") -> list[Word]:
    """Decode locally and return word timestamps on the source playback timeline."""
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("Install faster-whisper to use automatic clip selection") from exc

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    with TemporaryDirectory() as directory:
        audio = Path(directory) / "audio.wav"
        # Keep leading silence and timestamp gaps on the original audio/video clock.
        _run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(source.path), "-map", "0:a:0",
              "-af", "aresample=16000:async=1:first_pts=0", "-ac", "1", str(audio)])
        segments, _ = model.transcribe(str(audio), word_timestamps=True, vad_filter=True)
        return [Word(w.word.strip(), w.start, w.end) for s in segments for w in (s.words or [])]


_DEMO = re.compile(r"\b(?:let(?:'s| us) (?:try|run|test|build|open|show|see)|"
                   r"i(?:'ll| will) (?:try|run|test|build|show)|watch (?:what|how)|demo|walkthrough)\b", re.I)
_RESULT = re.compile(r"\b(?:as you can see|(?:here(?:'s| is)|that's) (?:the|our) (?:result|output)|"
                     r"(?:it|this|that) (?:worked|works)|(?:now|you) (?:can )?see|"
                     r"(?:the|our) (?:result|output)|successfully|so now)\b", re.I)
_RESULT_INTRO = re.compile(r"(?:here(?:'s| is) (?:the|our) (?:result|output)|as you can see)[.!:]?", re.I)
_DEPENDENT = re.compile(r"^(?:and|but|also|because|anyway|then|as (?:i|we) said|like before|"
                        r"in the last|you know|thanks for watching|don't forget)\b", re.I)
_TRAILING_QUOTES = '"”’)] '


def _sentences(words: list[Word], duration: float) -> list[Word]:
    usable = sorted((w for w in words if w.text.strip() and 0 <= w.start <= w.end and w.start < duration),
                    key=lambda word: word.start)
    sentences = []
    first = 0
    for i, word in enumerate(usable):
        if (word.text.rstrip(_TRAILING_QUOTES).endswith((".", "?", "!", "。", "？", "！"))
                or i + 1 == len(usable) or usable[i + 1].start - word.end >= 0.8):
            sentences.append(Word(" ".join(w.text.strip() for w in usable[first:i + 1]),
                                  usable[first].start, min(word.end, duration)))
            first = i + 1
    return sentences


def _excerpt(text: str) -> str:
    words = text.split()
    return " ".join(words[:9]) + ("…" if len(words) > 9 else "")


def _ranked_candidates(source: Source, words: list[Word]) -> list[tuple[Clip, float]]:
    sentences = _sentences(words, source.duration)
    candidates = []
    for i, setup in enumerate(sentences):
        before = sentences[i - 1].end if i else 0.0
        start = max(setup.start - 0.2, (before + setup.start) / 2) if before <= setup.start else setup.start
        is_demo = bool(_DEMO.search(setup.text))
        is_question = setup.text.rstrip(_TRAILING_QUOTES).endswith(("?", "？"))
        for j in range(i, len(sentences)):
            payoff = sentences[j]
            if payoff.end - start > 45:
                break
            after = sentences[j + 1].start if j + 1 < len(sentences) else source.duration
            pause = max(0, after - payoff.end)
            end = payoff.end + min(0.25, pause / 2)
            length = end - start
            closing = payoff.text.rstrip(_TRAILING_QUOTES)
            if not 25 <= length <= 45 or closing.endswith(("?", "？")) or _RESULT_INTRO.fullmatch(closing):
                continue
            reason = f'Opens with “{_excerpt(setup.text)}” and closes with “{_excerpt(payoff.text)}”.'
            score = 12 - abs(length - 34) / 4 + min(2, pause)
            follows_result_intro = j > i + 1 and _RESULT_INTRO.fullmatch(
                sentences[j - 1].text.rstrip(_TRAILING_QUOTES))
            if j > i and is_demo and (_RESULT.search(closing) or follows_result_intro):
                score += 40
                reason = f'Keeps the demo setup “{_excerpt(setup.text)}” with its result “{_excerpt(payoff.text)}”.'
            elif j > i and is_question and len(payoff.text.split()) >= 5:
                score += 35
                reason = f'Keeps the question “{_excerpt(setup.text)}” with the answer ending “{_excerpt(payoff.text)}”.'
            if _DEPENDENT.search(setup.text):
                score -= 8
            candidates.append((Clip(round(start, 6), round(end, 6), reason), score))
    return candidates


def suggest_clips(source: Source, words: list[Word]) -> list[Clip]:
    """Rank word-aligned, 25–45 second moments and return up to three distinct cuts."""
    # For each end time, keep the best compatible set of up to three clips.
    candidates = sorted(_ranked_candidates(source, words), key=lambda item: item[0].end)
    ends = [clip.end for clip, _ in candidates]
    best: list[list[tuple[float, tuple[Clip, ...]]]] = [[(0, ())] * 4]
    for i, (clip, score) in enumerate(candidates):
        previous = bisect_right(ends, clip.start, hi=i)
        row = [(0, ())]
        for limit in range(1, 4):
            prior_score, prior_clips = best[previous][limit - 1]
            row.append(max(best[-1][limit], (prior_score + score, prior_clips + (clip,)),
                           key=lambda result: (len(result[1]), result[0])))
        best.append(row)
    return list(best[-1][3][1])


def _visual_highlight(source: Source) -> Clip:
    length = min(34, source.duration)
    if length == source.duration:
        return Clip(0, length, "Keeps the whole video because it already fits in one short clip.")
    output = _run([
        "ffmpeg", "-v", "error", "-nostdin", "-i", str(source.path), "-map", "0:V:0", "-an",
        "-vf", "fps=2,scale=96:54,select='gte(scene,0)',metadata=mode=print:key=lavfi.scene_score:file=-",
        "-f", "null", "-",
    ])
    times, total = [], [0.0]
    for time, score in re.findall(r"pts_time:\s*(\S+)\s+lavfi\.scene_score=([0-9.]+)", output):
        times.append(float(time))
        # Cap any single scene change so sustained activity beats one abrupt edit.
        total.append(total[-1] + min(0.1, float(score)))
    if total[-1] == 0:
        return Clip(0, length, "Uses the opening because the scan found no distinct speech or visual highlight.")

    last_start = source.duration - length
    starts = [0.0, last_start, *(min(last_start, max(0, t - length / 2)) for t in times)]
    start = max(starts, key=lambda t: total[bisect_right(times, t + length)] - total[bisect_right(times, t)])
    return Clip(round(start, 6), min(round(start + length, 6), source.duration),
                "Selected the stretch with the most sustained visual activity.")


def create_best_clip(source: Source, output_dir: str | Path, *, model_size: str = "small") -> Export:
    """Pick one highlight from a saved video and export it without a timestamp prompt."""
    candidates = _ranked_candidates(source, transcribe(source, model_size=model_size)) if source.duration > 25 else []
    clip = max(candidates, key=lambda item: item[1])[0] if candidates else _visual_highlight(source)
    return export_clip(source, clip, output_dir)


def export_clip(source: Source, clip: Clip, output_dir: str | Path) -> Export:
    """Re-encode both tracks from the same seek and publish a verified MP4."""
    selection = select_manual(source, clip.start, clip.end)
    start, end = selection.start, selection.end
    duration = end - start
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{source.path.stem}-{start:.6f}-{end:.6f}.mp4"
    with TemporaryDirectory(dir=directory) as staging:
        output = Path(staging) / "clip.mp4"
        _run([
            "ffmpeg", "-v", "error", "-xerror", "-nostdin", "-ss", f"{start:.6f}", "-accurate_seek",
            "-i", str(source.path), "-t", f"{duration:.6f}", "-map", "0:V:0", "-map", "0:a:0",
            "-map_chapters", "-1", "-fps_mode", "passthrough", "-vf", "scale=ceil(iw/2)*2:ceil(ih/2)*2",
            "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(output),
        ])
        container, video, audio = _probe(output)
        actual = float(container["duration"])
        rate = video.get("avg_frame_rate", "0/0")
        fps = float(Fraction(rate)) if rate != "0/0" else 0
        tolerance = max(0.10, 2 / fps) if fps > 0 else 0.10
        if (video["codec_name"] != "h264" or audio["codec_name"] != "aac"
                or not all(float(s.get("duration", "nan")) > 0 for s in (video, audio))
                or not math.isfinite(actual) or abs(actual - duration) > tolerance):
            raise RuntimeError(f"MP4 verification failed: expected H.264/AAC and {duration:g}s, got {actual:g}s")
        output.replace(destination)
    return Export(destination, start, end, actual, clip.reason)
