import os
import re
import json
import base64
import subprocess
import html
import time
import random
import sys
from pathlib import Path
from datetime import datetime, timezone

import requests
import xml.etree.ElementTree as ET


# ============================================================
# PATHS / ENVIRONMENT
# ============================================================

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "work"
WORK.mkdir(exist_ok=True)

GEMINI = os.environ.get("GEMINI_API_KEY")
PEXELS = os.environ.get("PEXELS_API_KEY")
YT_CLIENT_ID = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
YT_CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
YT_REFRESH = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()

if not GEMINI:
    raise RuntimeError("Missing GEMINI_API_KEY GitHub secret")

# Pexels is optional: this channel now uses the supplied opener as the full-video background.

for n, v in [
    ("YOUTUBE_CLIENT_ID", YT_CLIENT_ID),
    ("YOUTUBE_CLIENT_SECRET", YT_CLIENT_SECRET),
    ("YOUTUBE_REFRESH_TOKEN", YT_REFRESH),
]:
    if not v:
        raise RuntimeError(f"Missing {n} GitHub secret")


REQUIRES_NEWS = True  # Legacy mode; the evergreen pipeline disables this.


# ============================================================
# GEMINI MODELS
# ============================================================

GEMINI_TEXT_MODEL = "gemini-3.5-flash-lite"
GEMINI_TEXT_FALLBACKS = ["gemini-3.1-flash-lite", "gemini-3.8-flash"]
GEMINI_TTS_MODEL = "gemini-2.5-flash-preview-tts"


# ============================================================
# GEMINI TEXT GENERATION
# ============================================================

def gemini_generate(prompt, temperature=0.9):
    """Generate with the current Gemini model, falling back to a current Lite model."""
    retry_statuses = {408, 429, 500, 502, 503, 504}
    model_chain = [GEMINI_TEXT_MODEL] + [
        model for model in GEMINI_TEXT_FALLBACKS if model != GEMINI_TEXT_MODEL
    ]
    last_error = None

    for model in model_chain:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": prompt
                        }
                    ]
                }
            ],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": 9000
            }
        }
        # Gemini 3.8 supports explicit low thinking. Do not send legacy
        # thinkingBudget=0: that parameter belongs to earlier model families.
        if model == "gemini-3.8-flash":
            payload["generationConfig"]["thinkingConfig"] = {
                "thinkingLevel": "low"
            }

        model_succeeded = False
        for attempt in range(1, 4):
            try:
                print(f"Gemini text model {model}, attempt {attempt}/3...")
                response = requests.post(
                    url,
                    headers={
                        "x-goog-api-key": GEMINI,
                        "Content-Type": "application/json"
                    },
                    json=payload,
                    timeout=(30, 300)
                )

                if response.status_code in retry_statuses:
                    last_error = (
                        f"{model} HTTP {response.status_code}: "
                        f"{response.text[:800]}"
                    )
                    if attempt < 3:
                        wait_time = min(30, 5 * (2 ** (attempt - 1)))
                        print(
                            f"Temporary Gemini error; retrying {model} "
                            f"in {wait_time}s..."
                        )
                        time.sleep(wait_time)
                        continue
                    print(f"Model {model} unavailable after retries; trying next model.")
                    break

                if response.status_code >= 400:
                    raise RuntimeError(
                        f"Gemini text API {response.status_code} on {model}: "
                        f"{response.text[:1200]}"
                    )

                data = response.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    last_error = f"{model} returned no candidates"
                    print(last_error)
                    break

                parts = candidates[0].get("content", {}).get("parts", [])
                text_parts = [
                    part.get("text", "")
                    for part in parts
                    if part.get("text")
                ]
                generated = "".join(text_parts).strip()
                if generated:
                    print(f"Gemini generation succeeded with {model}.")
                    return generated

                last_error = (
                    f"{model} returned no text content; "
                    f"finishReason={candidates[0].get('finishReason')!r}"
                )
                print(last_error)
                break

            except requests.exceptions.Timeout as exc:
                last_error = f"{model} timeout on attempt {attempt}: {exc}"
                if attempt < 3:
                    wait_time = min(30, 5 * (2 ** (attempt - 1)))
                    print(f"Gemini timed out; retrying {model} in {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    print(f"Model {model} timed out after retries; trying next model.")

            except requests.exceptions.RequestException as exc:
                last_error = f"{model} network error: {exc}"
                if attempt < 3:
                    wait_time = min(30, 5 * (2 ** (attempt - 1)))
                    print(f"Gemini network error; retrying {model} in {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    print(f"Model {model} network failure; trying next model.")

        if model_succeeded:
            break

    raise RuntimeError(
        "Gemini text generation failed on all configured current models. "
        f"Last error: {last_error}"
    )



# ============================================================
# CURRENT NEWS
# ============================================================

def fetch_news():
    # Search the actual Google News RSS search endpoint and prioritize recent stories.
    q = (
        "(AI OR \"artificial intelligence\" OR technology OR science OR business "
        "OR gaming OR entertainment OR space OR cybersecurity OR \"social media\" "
        "OR education OR jobs OR climate) when:7d"
    )

    url = "https://news.google.com/rss/search"

    params = {
        "hl": "en-US",
        "gl": "US",
        "ceid": "US:en",
        "q": q
    }

    last_error = None
    for attempt in range(1, 5):
        try:
            print(f"Google News RSS attempt {attempt}/4...")
            r = requests.get(
                url,
                params=params,
                timeout=(15, 45),
                headers={"User-Agent": "Mozilla/5.0"}
            )
            r.raise_for_status()
            root = ET.fromstring(r.text)
            items = []

            for item in root.findall(".//item")[:30]:
                title = item.findtext("title") or ""
                link = item.findtext("link") or ""
                pub = item.findtext("pubDate") or ""
                source = item.findtext("source") or ""

                if title:
                    items.append(
                        {
                            "title": title,
                            "source": source,
                            "pubDate": pub,
                            "link": link
                        }
                    )

            if items:
                return items[:20]

            raise RuntimeError("Google News RSS returned no usable headlines.")
        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        ) as exc:
            last_error = str(exc)
            wait = 4 * attempt
            print(f"Google News temporary failure; retrying in {wait}s...")
            time.sleep(wait)
        except ET.ParseError as exc:
            last_error = f"RSS parse error: {exc}"
            wait = 4 * attempt
            print(f"Google News RSS parse failed; retrying in {wait}s...")
            time.sleep(wait)
        except requests.exceptions.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status in {429, 500, 502, 503, 504} and attempt < 4:
                last_error = str(exc)
                wait = 4 * attempt
                print(f"Google News HTTP {status}; retrying in {wait}s...")
                time.sleep(wait)
                continue
            raise

    raise RuntimeError(f"Google News fetch failed after 4 attempts: {last_error}")


# ============================================================
# EPISODE GENERATION
# ============================================================

def make_episode(news=None):

    from content_guard import recent_context

    previous_episodes = recent_context(ROOT, limit=25)

    prompt = f"""
You are the lead writer and audience editor for THE TWO TAKES, a practical English-learning conversation podcast.

AUDIENCE:
A2–B1 English learners, especially young adults in Bangladesh, India, Pakistan and Vietnam. They want English they can actually use in daily life, work, travel, study and social situations.

HOSTS:
Himel: curious, quick-witted, calm, youthful and natural.
Niha: warm, sharp, thoughtful, expressive and confident.

RECENTLY PUBLISHED EPISODES — DO NOT REPEAT OR PARAPHRASE THESE:
{previous_episodes}

EDITORIAL DIRECTION:
Choose ONE highly relatable, specific real-life situation or problem that an English learner genuinely faces. Prefer a vivid situation with a small stake, surprise, misunderstanding, awkward moment, decision or useful outcome. Do not make another generic lesson such as "speak with confidence", "daily routine", "small talk tips" or "learn useful phrases".
Potential territory includes travel problems, first-day-at-work moments, group conversations, online meetings, renting a room, customer service, making plans, misunderstandings, interviews, social invitations and listening traps. Select a fresh angle not already covered above.
Batch story seed: {os.environ.get("BATCH_STORY_SEED", "").strip() or "Choose a new practical scenario not covered in the previous episodes."}
Treat the batch story seed as the central situation, not a loose suggestion. Make the plot, examples and dialogue specific to it.
The episode must teach practical English naturally through an entertaining conversation—not sound like a classroom lecture.

Write an ORIGINAL two-host script of 650–750 spoken words, with at least 30 dialogue turns and balanced participation. Aim for a focused 5–6 minute episode, not a padded lecture.

RETENTION STRUCTURE:
1. Open in the middle of a specific real-life moment with a short spoken line that creates immediate curiosity. No greeting, channel introduction, generic question or "welcome back".
2. By 10 seconds, make the problem and the viewer's reason to stay unmistakable. Delay explanations until after the scene has started.
3. Let Himel and Niha react like real people, ask follow-up questions and occasionally disagree.
4. Teach 3–5 useful, natural expressions in context. Explain meaning briefly without breaking the conversation.
5. Include one realistic mistake or misunderstanding and show a natural correction.
6. End with a short speaking/listening challenge viewers can answer in the comments, plus a concise outro.

WRITING RULES:
- Natural spoken English at A2–B1 level; clear but not childish.
- Short, varied turns; usually 1–2 sentences each.
- Specific details and concrete examples; avoid generic motivational filler.
- No repeated hook formula, repeated dialogue beats or recycled examples from recent episodes.
- Do not invent statistics, quotes or factual claims.
- Accurate, useful English; no awkward textbook phrases.
- The first 10 seconds must deliver a concrete problem, not a general promise.
- Build one clear mini-story: situation, complication, natural reactions, useful phrases, resolution and a short viewer practice.
- Make the title compelling, specific and accurate, under 60 characters. Vary title structures; do not begin more than one title in every five episodes with "How to". Avoid repeating the thumbnail wording.
- Thumbnail text must be 2–4 short words, readable on a phone, and create curiosity without misleading viewers.

Return ONLY these fields, with no Markdown fences or extra commentary:
TITLE: ...
TOPIC: ...
VISUAL_KEYWORDS: keyword1, keyword2, keyword3, keyword4, keyword5
DESCRIPTION_HOOK: one compelling sentence
THUMBNAIL_TEXT: 2–4 words
SCRIPT:
Himel: ...
Niha: ...
...
END_SCRIPT
"""

    text = gemini_generate(prompt, 0.85)

    if not text:
        raise RuntimeError("Gemini returned an empty episode response")

    print("\nGemini episode response received.")
    print(f"Response length: {len(text)} characters")

    text = re.sub(r"```(?:text|txt|markdown)?", "", text, flags=re.I)
    text = text.replace("```", "").strip()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.strip()

    def extract_field(name, next_fields):
        pattern = (
            rf"(?im)^[ \t]*{re.escape(name)}[ \t]*:"
            rf"[ \t]*(.*?)(?=\n[ \t]*(?:"
            + "|".join(re.escape(x) for x in next_fields)
            + r")[ \t]*:|\Z)"
        )
        match = re.search(pattern, text, re.S)
        return match.group(1).strip() if match else ""

    title = extract_field(
        "TITLE",
        ["TOPIC", "VISUAL_KEYWORDS", "DESCRIPTION_HOOK", "SCRIPT"]
    )
    topic = extract_field(
        "TOPIC",
        ["VISUAL_KEYWORDS", "DESCRIPTION_HOOK", "SCRIPT"]
    )
    keywords = extract_field(
        "VISUAL_KEYWORDS",
        ["DESCRIPTION_HOOK", "SCRIPT"]
    )
    hook = extract_field("DESCRIPTION_HOOK", ["THUMBNAIL_TEXT", "SCRIPT"])
    thumbnail_text = extract_field("THUMBNAIL_TEXT", ["SCRIPT"])

    script_match = re.search(
        r"(?is)^[ \t]*SCRIPT[ \t]*:[ \t]*\n?(.*?)(?:^[ \t]*END_SCRIPT[ \t]*$|\Z)",
        text
    )

    script = script_match.group(1).strip() if script_match else ""

    if not script:
        fallback = re.search(
            r"(?is)SCRIPT\s*:\s*(.*?)(?:END_SCRIPT|$)",
            text
        )
        if fallback:
            script = fallback.group(1).strip()

    script = re.sub(
        r"(?im)^[ \t]*END_SCRIPT[ \t]*$",
        "",
        script
    ).strip()

    missing = []
    if not title:
        missing.append("TITLE")
    if not topic:
        missing.append("TOPIC")
    if not keywords:
        missing.append("VISUAL_KEYWORDS")
    if not hook:
        missing.append("DESCRIPTION_HOOK")
    if not thumbnail_text:
        missing.append("THUMBNAIL_TEXT")
    if not script:
        missing.append("SCRIPT")

    if missing:
        debug_file = WORK / "gemini_episode_raw.txt"
        debug_file.write_text(text, encoding="utf-8")
        raise RuntimeError(
            "Gemini episode response was incomplete. "
            f"Missing: {', '.join(missing)}. "
            f"Raw response saved to: {debug_file}"
        )

    title = re.sub(r"\s+", " ", title).strip().strip('"').strip("'").strip()
    topic = re.sub(r"\s+", " ", topic).strip().strip('"').strip("'").strip()
    hook = re.sub(r"\s+", " ", hook).strip().strip('"').strip("'").strip()
    thumbnail_text = re.sub(r"\s+", " ", thumbnail_text).strip().strip('"').strip("'").strip()

    keyword_list = []
    for k in keywords.split(","):
        k = k.strip()
        k = re.sub(r"^[\-\*\d\.\)\s]+", "", k).strip()
        k = k.strip('"').strip("'").strip()
        if k:
            keyword_list.append(k)

    keyword_list = keyword_list[:5]

    if not keyword_list:
        keyword_list = [
            "everyday English",
            "real life conversation",
            "English listening",
            "speaking practice",
            "daily situation"
        ]

    script_lines = []
    for raw_line in script.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if re.match(r"^(Himel|Niha)\s*:", line, re.I):
            line = re.sub(
                r"^(Himel|Niha)\s*:\s*",
                lambda m: (
                    "Himel: "
                    if m.group(1).lower() == "himel"
                    else "Niha: "
                ),
                line,
                flags=re.I
            )
            script_lines.append(line)

    script = "\n".join(script_lines).strip()
    word_count = len(script.split())

    print(f"Parsed episode: {word_count} script words")

    if not 650 <= word_count <= 750:
        debug_file = WORK / "gemini_episode_raw.txt"
        debug_file.write_text(text, encoding="utf-8")
        raise RuntimeError(
            f"Generated script has {word_count} words; expected 650–750 for the 5–6 minute format. "
            f"Raw response saved to: {debug_file}"
        )

    return (
        title[:100],
        topic[:300],
        keyword_list,
        hook[:500],
        thumbnail_text[:40],
        script
    )


# ============================================================
# TTS CHUNKING
# ============================================================

def split_script_for_tts(script, max_chars=6000):
    dialogue_lines = []

    for raw_line in script.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^(Himel|Niha):", line, re.I):
            dialogue_lines.append(line)

    if not dialogue_lines:
        raise RuntimeError("Could not find Himel/Niha dialogue in generated script")

    chunks = []
    current = []
    current_length = 0

    for line in dialogue_lines:
        line_length = len(line) + 1
        if current and current_length + line_length > max_chars:
            chunks.append("\n".join(current))
            current = []
            current_length = 0
        current.append(line)
        current_length += line_length

    if current:
        chunks.append("\n".join(current))

    return chunks


# ============================================================
# GEMINI TTS SINGLE CHUNK
# ============================================================

def tts_chunk(chunk_text, chunk_number, total_chunks):
    print(f"TTS chunk {chunk_number}/{total_chunks} ({len(chunk_text)} characters)...")

    prompt = f"""
Perform this podcast conversation as a natural, polished two-person English show.

Himel should sound confident, curious and youthful.

Niha should sound warm, intelligent and expressive.

Use subtle conversational rhythm, natural pauses and emphasis.

Do not add words that are not in the transcript.

Keep the speaker identities exactly as written.

TRANSCRIPT:

{chunk_text}
"""

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_TTS_MODEL}:generateContent"
    )

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "multiSpeakerVoiceConfig": {
                    "speakerVoiceConfigs": [
                        {
                            "speaker": "Himel",
                            "voiceConfig": {
                                "prebuiltVoiceConfig": {
                                    "voiceName": "Puck"
                                }
                            }
                        },
                        {
                            "speaker": "Niha",
                            "voiceConfig": {
                                "prebuiltVoiceConfig": {
                                    "voiceName": "Kore"
                                }
                            }
                        }
                    ]
                },
                "languageCode": "en-US"
            }
        }
    }

    retry_statuses = {429, 500, 502, 503, 504}
    last_error = None

    for attempt in range(1, 5):
        try:
            print(f"  Gemini TTS attempt {attempt}/4...")

            r = requests.post(
                url,
                headers={
                    "x-goog-api-key": GEMINI,
                    "Content-Type": "application/json"
                },
                json=payload,
                timeout=(30, 150)
            )

            if r.status_code in retry_statuses:
                last_error = (
                    f"Gemini TTS temporary error "
                    f"{r.status_code}: {r.text[:500]}"
                )
                wait_time = 5 * attempt + random.uniform(0, 3)
                print(
                    f"  Temporary Gemini error. "
                    f"Retrying in {wait_time:.1f}s..."
                )
                time.sleep(wait_time)
                continue

            if r.status_code >= 400:
                raise RuntimeError(
                    f"Gemini TTS API {r.status_code}: {r.text[:1200]}"
                )

            data = r.json()
            candidates = data.get("candidates", [])

            if not candidates:
                raise RuntimeError("Gemini TTS returned no candidates")

            parts = candidates[0].get("content", {}).get("parts", [])
            audio_parts = []

            for part in parts:
                inline = part.get("inlineData")
                if inline and inline.get("data"):
                    audio_parts.append(base64.b64decode(inline["data"]))

            if not audio_parts:
                raise RuntimeError("Gemini TTS returned no audio data")

            return b"".join(audio_parts)

        except requests.exceptions.Timeout as e:
            last_error = f"Gemini TTS timeout on attempt {attempt}: {e}"
            wait_time = 5 * attempt
            print(f"  TTS timed out. Retrying in {wait_time}s...")
            time.sleep(wait_time)

        except requests.exceptions.RequestException as e:
            last_error = f"Gemini TTS network error: {e}"
            wait_time = 5 * attempt
            print(f"  Network error. Retrying in {wait_time}s...")
            time.sleep(wait_time)

    raise RuntimeError(
        f"Gemini TTS failed after 4 attempts. Last error: {last_error}"
    )


# ============================================================
# TTS FULL PODCAST
# ============================================================

def tts(script):
    chunks = split_script_for_tts(script, max_chars=6000)
    print(f"Splitting podcast into {len(chunks)} TTS chunks.")

    all_pcm = bytearray()

    for i, chunk in enumerate(chunks, 1):
        pcm_data = tts_chunk(chunk, i, len(chunks))
        all_pcm.extend(pcm_data)
        if i < len(chunks):
            time.sleep(2)

    pcm = WORK / "voice.pcm"
    pcm.write_bytes(bytes(all_pcm))

    wav = WORK / "voice.wav"

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "s16le",
            "-ar", "24000",
            "-ac", "1",
            "-i", str(pcm),
            str(wav)
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )

    print(f"Combined TTS audio: {wav}")
    return wav


# ============================================================
# PEXELS VIDEOS
# ============================================================

def pexels_videos(keywords):
    clips = []

    for kw in keywords[:4]:
        print(f"Searching Pexels for: {kw}")

        r = requests.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": PEXELS},
            params={
                "query": kw,
                "per_page": 8,
                "orientation": "landscape",
                "size": "medium"
            },
            timeout=30
        )

        if r.status_code >= 400:
            print(
                f"Pexels search failed for '{kw}': {r.status_code}"
            )
            continue

        for v in r.json().get("videos", []):
            files = v.get("video_files", [])
            files = [
                f for f in files
                if f.get("width", 0) >= 1000
                and f.get("height", 0) >= 500
            ]

            if not files:
                continue

            files = sorted(
                files,
                key=lambda x: abs(
                    (
                        x.get("width", 1920)
                        / max(x.get("height", 1080), 1)
                    ) - 16 / 9
                )
            )

            f = files[0]

            clips.append(
                (
                    f["link"],
                    v.get("duration", 8),
                    v.get("url", ""),
                    v.get("user", {}).get("name", "Pexels creator")
                )
            )

        if len(clips) >= 8:
            break

    seen = set()
    out = []

    for x in clips:
        if x[0] not in seen:
            seen.add(x[0])
            out.append(x)

    out = out[:8]

    for i, (url, dur, page, creator) in enumerate(out):
        print(f"Downloading Pexels clip {i + 1}/{len(out)}...")
        p = WORK / f"clip_{i}.mp4"

        with requests.get(
            url,
            stream=True,
            timeout=60,
            headers={"User-Agent": "Mozilla/5.0"}
        ) as rr:
            rr.raise_for_status()
            with open(p, "wb") as f:
                for chunk in rr.iter_content(1024 * 1024):
                    if chunk:
                        f.write(chunk)

        out[i] = (str(p), dur, page, creator)

    if not out:
        raise RuntimeError(
            "No Pexels clips were returned. Check PEXELS_API_KEY or try again later."
        )

    print(f"Downloaded {len(out)} Pexels clips.")
    return out


# ============================================================
# SUBTITLES
# ============================================================

def make_srt(script, audio_seconds):
    lines = []

    for line in script.splitlines():
        line = line.strip()
        if re.match(r"^(Himel|Niha):", line, re.I):
            lines.append(
                re.sub(r"^(Himel|Niha):\s*", "", line, flags=re.I)
            )

    words = sum(len(x.split()) for x in lines) or 1
    t = 0.0
    s = []

    for text in lines:
        dur = max(
            2.0,
            audio_seconds * (len(text.split()) / words)
        )
        start = t
        end = min(audio_seconds, t + dur)
        if end - start > 18:
            end = start + 18

        s.append((start, end, text))
        t = end

        if t >= audio_seconds:
            break

    def ts(x):
        ms = int(round(x * 1000))
        h = ms // 3600000
        ms %= 3600000
        m = ms // 60000
        ms %= 60000
        sec = ms // 1000
        ms %= 1000
        return f"{h:02}:{m:02}:{sec:02},{ms:03}"

    srt_path = WORK / "captions.srt"

    with open(srt_path, "w", encoding="utf-8") as f:
        for i, (a, b, text) in enumerate(s, 1):
            f.write(
                f"{i}\n"
                f"{ts(a)} --> {ts(b)}\n"
                f"{text}\n\n"
            )

    return srt_path


# ============================================================
# MEDIA DURATION
# ============================================================

def duration(path):
    p = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path)
        ],
        capture_output=True,
        text=True,
        check=True
    )

    return float(p.stdout.strip())


# ============================================================
# VIDEO RENDER
# ============================================================

def render_video(wav, clips, srt, title):
    processed = []

    for i, (p, dur, page, creator) in enumerate(clips):
        out = WORK / f"v_{i}.mp4"

        subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", p,
                "-t", str(min(max(float(dur), 5), 14)),
                "-vf",
                (
                    "scale=1280:720:"
                    "force_original_aspect_ratio=increase,"
                    "crop=1280:720,"
                    "setsar=1,"
                    "fps=30"
                ),
                "-an",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "28",
                str(out)
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

        processed.append(out)

    if not processed:
        raise RuntimeError("No processed video clips available.")

    concat = WORK / "concat.txt"
    with open(concat, "w", encoding="utf-8") as f:
        for _ in range(20):
            for p in processed:
                f.write(f"file '{p.as_posix()}'\n")

    bg = WORK / "bg.mp4"
    audio_duration = duration(wav)

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat),
            "-t", str(audio_duration + 1),
            "-an",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "28",
            str(bg)
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )

    final = WORK / "the_two_takes.mp4"

    subtitle_path = str(srt).replace("\\", "/").replace("'", "\\'")

    vf = (
        "drawbox="
        "x=0:y=0:w=iw:h=72:"
        "color=black@0.68:t=fill,"
        "drawtext="
        "fontfile=/usr/share/fonts/"
        "truetype/dejavu/"
        "DejaVuSans-Bold.ttf:"
        "text='THE TWO TAKES':"
        "x=36:y=22:"
        "fontsize=30:"
        "fontcolor=white,"
        f"subtitles='{subtitle_path}':"
        "force_style="
        "'FontName=DejaVu Sans,"
        "FontSize=18,"
        "Outline=2,"
        "Shadow=1,"
        "Alignment=2,"
        "MarginV=34'"
    )

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(bg),
            "-i", str(wav),
            "-t", str(audio_duration),
            "-vf", vf,
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "28",
            "-c:a", "aac",
            "-b:a", "128k",
            "-shortest",
            str(final)
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )

    return final


# ============================================================
# THUMBNAIL
# ============================================================

def make_thumbnail(title, topic, thumbnail_text):
    """Render concise, mobile-first thumbnail copy with a clear hierarchy."""
    headline = html.escape(str(thumbnail_text or title).strip().upper()[:42])
    title_safe = html.escape(str(title).strip()[:100])
    words = headline.split()
    if len(words) > 4:
        headline = html.escape(" ".join(words[:4]))

    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="720">
    <defs>
      <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#101827"/>
        <stop offset="1" stop-color="#263b56"/>
      </linearGradient>
      <linearGradient id="accent" x1="0" y1="0" x2="1" y2="0">
        <stop offset="0" stop-color="#49d6c8"/>
        <stop offset="1" stop-color="#7be7a5"/>
      </linearGradient>
    </defs>
    <rect width="1280" height="720" fill="url(#bg)"/>
    <circle cx="1080" cy="140" r="260" fill="#ffffff" opacity=".045"/>
    <circle cx="170" cy="650" r="250" fill="#ffffff" opacity=".035"/>
    <rect x="72" y="74" width="10" height="572" rx="5" fill="url(#accent)"/>
    <text x="120" y="118" font-family="DejaVu Sans" font-size="30" font-weight="bold" letter-spacing="3" fill="#b9d4e8">THE TWO TAKES</text>
    <text x="120" y="345" font-family="DejaVu Sans" font-size="92" font-weight="bold" fill="#ffffff">{headline}</text>
    <rect x="120" y="400" width="150" height="8" rx="4" fill="url(#accent)"/>
    <text x="120" y="475" font-family="DejaVu Sans" font-size="30" fill="#d6e2ee">REAL-LIFE ENGLISH • HIMEL × NIHA</text>
    <text x="120" y="630" font-family="DejaVu Sans" font-size="22" fill="#9fb4c8">{title_safe}</text>
    </svg>'''

    svgfile = WORK / "thumb.svg"
    svgfile.write_text(svg, encoding="utf-8")
    jpg = WORK / "thumbnail.jpg"
    subprocess.run(
        ["convert", str(svgfile), "-quality", "92", str(jpg)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    return jpg

# ============================================================
# YOUTUBE UPLOAD
# ============================================================

def youtube_upload(video, thumb, title, topic, script, hook, credits):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    print("Authenticating with YouTube...")

    creds = Credentials(
        None,
        refresh_token=YT_REFRESH,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
        # Upload requires the YouTube upload scope. Keep this explicit so a
        # read-only refresh token fails early instead of reaching the upload call.
        scopes=[
            "https://www.googleapis.com/auth/youtube.upload"
        ]
    )

    creds.refresh(Request())

    yt = build("youtube", "v3", credentials=creds)

    metadata_path = WORK / "youtube_metadata.json"
    metadata = {}
    if metadata_path.exists():
        try:
            metadata = json.loads(
                metadata_path.read_text(encoding="utf-8")
            )
        except Exception:
            metadata = {}

    search_phrases = metadata.get("search_phrases", [])
    if not isinstance(search_phrases, list):
        search_phrases = []
    search_phrases = [
        str(x).strip() for x in search_phrases if str(x).strip()
    ][:8]

    hashtags = metadata.get("hashtags", [])
    if not isinstance(hashtags, list):
        hashtags = []
    hashtags = [
        str(x).strip()
        for x in hashtags
        if str(x).strip().startswith("#")
    ][:5]

    description_parts = [
        hook.strip(),
        "Practice English with Himel and Niha through a lively, friendly conversation "
        "with natural reactions, useful everyday phrases, and guided speaking practice.",
        f"Topic: {topic.strip()}",
        "Listen for practical phrases, then practise speaking with the hosts.",
        "Question for you: Which phrase will you try today? Leave one example in the comments.",
    ]
    if search_phrases:
        description_parts.append(
            "In this episode: " + ", ".join(search_phrases[:5]) + "."
        )

    chapters_path = WORK / "chapters.txt"
    if chapters_path.exists():
        try:
            chapter_lines = [
                line.strip()
                for line in chapters_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            # YouTube chapters are useful only when there are several valid markers.
            if len(chapter_lines) >= 3 and chapter_lines[0].startswith("00:00"):
                description_parts.append("CHAPTERS\n" + "\n".join(chapter_lines))
        except OSError as exc:
            print(f"Could not include chapters in description: {exc}")

    if hashtags:
        description_parts.append(" ".join(hashtags))
    description_parts.append("Visual credits: Pexels (used via the Pexels API).")
    description = "\n\n".join(
        part for part in description_parts if part
    )

    tags = [
        "The Two Takes",
        "English learning",
        "English podcast",
        "English speaking",
        "English conversation",
        "English conversation practice",
        "spoken English",
        "English listening",
        "shadowing practice",
        "daily English",
    ] + search_phrases[:6]

    # Keep tags unique and bounded.
    cleaned_tags = []
    for tag in tags:
        tag = str(tag).strip()
        if tag and tag.lower() not in {
            x.lower() for x in cleaned_tags
        }:
            cleaned_tags.append(tag)

    batch_long_at = os.environ.get("BATCH_LONG_PUBLISH_AT", "").strip()
    if batch_long_at:
        scheduled_time = datetime.fromisoformat(batch_long_at.replace("Z", "+00:00"))
        if scheduled_time.tzinfo is None:
            raise RuntimeError("BATCH_LONG_PUBLISH_AT must include a timezone offset")
        if scheduled_time <= datetime.now(scheduled_time.tzinfo):
            raise RuntimeError("BATCH_LONG_PUBLISH_AT must be in the future")
        video_status = {
            "privacyStatus": "private",
            "publishAt": scheduled_time.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "selfDeclaredMadeForKids": False
        }
    else:
        video_status = {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False
        }

    body = {
        "snippet": {
            "title": title,
            "description": description[:4900],
            "categoryId": "27",
            "tags": cleaned_tags[:15]
        },
        "status": video_status
    }

    print(f"Uploading video: {video}")

    req = yt.videos().insert(
        part="snippet,status",
        body=body,
        media_body=MediaFileUpload(
            str(video),
            chunksize=-1,
            resumable=True
        )
    )

    resp = req.execute(num_retries=5)
    vid = resp["id"]
    if batch_long_at:
        returned_status = resp.get("status", {})
        expected_publish_at = video_status["publishAt"]
        if (
            returned_status.get("privacyStatus") != "private"
            or returned_status.get("publishAt") != expected_publish_at
        ):
            raise RuntimeError(
                "YouTube accepted the long video but did not confirm the requested schedule. "
                f"Returned status: {returned_status!r}"
            )
        print(f"LONG_VIDEO_SCHEDULE_CONFIRMED: {vid} at {expected_publish_at}")
    else:
        print(f"YouTube upload complete. Video ID: {vid}")

    print("Uploading thumbnail...")
    thumbnail_uploaded = False
    try:
        yt.thumbnails().set(
            videoId=vid,
            media_body=MediaFileUpload(
                str(thumb),
                mimetype="image/jpeg"
            )
        ).execute(num_retries=5)
        thumbnail_uploaded = True
        print(f"THUMBNAIL_UPLOAD_CONFIRMED: {vid}")
    except Exception as exc:
        # Thumbnail failure must not strand a valid scheduled video or cause
        # a retry to upload a duplicate episode.
        print(
            f"THUMBNAIL_UPLOAD_WARNING: {type(exc).__name__}: {exc}. "
            "Continuing because the video schedule is already confirmed."
        )

    upload_info = {
        "video_id": vid,
        "title": title[:100],
        "topic": topic[:300],
        "link": f"https://youtu.be/{vid}",
        "kind": "Podcast",
        "privacy": "private" if batch_long_at else "public",
        "scheduled_for": body["status"].get("publishAt"),
        "thumbnail_uploaded": thumbnail_uploaded,
        "published": datetime.now(timezone.utc).isoformat(),
    }
    (WORK / "youtube_upload.json").write_text(
        json.dumps(upload_info, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # Record the published episode only after YouTube has accepted the upload.
    # This makes future runs reject the same title/topic/script.
    try:
        from content_guard import record_content
        record_content(
            ROOT,
            vid,
            title,
            topic,
            script,
            "Podcast",
            upload_info["published"],
        )
        print("Content history updated.")
    except Exception as exc:
        raise RuntimeError(
            f"YouTube upload succeeded but content history could not be updated: {exc}"
        ) from exc

    print(f"Published: https://youtu.be/{vid}")



# ============================================================
# GROWTH PACK
# ============================================================


def youtube_upload_one_short(topic):
    """Schedule one Short from this episode for its assigned weekly slot.

    Tuesday supplies Wednesday; Saturday supplies Sunday. Shorts are uploaded
    privately and scheduled for 08:00 Asia/Dhaka using YouTube's publishAt field.
    """
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    manifest_path = WORK / "shorts" / "shorts_manifest.json"
    if not manifest_path.exists():
        print("No Shorts manifest; skipping automatic Shorts scheduling.")
        return []

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Could not read Shorts manifest; skipping scheduling: {exc}")
        return []

    if not isinstance(manifest, list) or not manifest:
        print("No eligible Shorts were rendered; skipping scheduling.")
        return []

    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials(
        None,
        refresh_token=YT_REFRESH,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    creds.refresh(Request())
    yt = build("youtube", "v3", credentials=creds)

    episode_info_path = WORK / "youtube_upload.json"
    episode_url = ""
    if episode_info_path.exists():
        try:
            episode_url = str(json.loads(
                episode_info_path.read_text(encoding="utf-8")
            ).get("link", "")).strip()
        except (OSError, json.JSONDecodeError):
            pass

    local_now = datetime.now(ZoneInfo("Asia/Dhaka"))
    batch_short_at = os.environ.get("BATCH_SHORT_PUBLISH_AT", "").strip()
    batch_short_time = None
    if batch_short_at:
        batch_short_time = datetime.fromisoformat(batch_short_at.replace("Z", "+00:00"))
        if batch_short_time.tzinfo is None or batch_short_time <= datetime.now(batch_short_time.tzinfo):
            raise RuntimeError("BATCH_SHORT_PUBLISH_AT must be a future ISO-8601 time with timezone")
    from publishing_schedule import short_publish_offsets
    day_offsets = (0,) if batch_short_time else short_publish_offsets(local_now.weekday())
    if not day_offsets:
        # Manual recovery runs can happen on any weekday. Preserve the user's
        # long-video -> next-day Short promise instead of silently skipping it.
        day_offsets = (1,)
        print(
            f"Non-scheduled recovery run on weekday {local_now.weekday()}; "
            "scheduling one Short for the next day at 08:00 Asia/Dhaka."
        )

    if len(manifest) < len(day_offsets):
        print(
            f"Only {len(manifest)} Short candidate(s) are available; "
            f"{len(day_offsets)} were planned for this episode."
        )

    results = []
    # Tuesday supplies Wednesday; Saturday supplies Sunday. This produces two Shorts per week.
    for short_number, (day_offset, selected) in enumerate(
        zip(day_offsets, manifest[:len(day_offsets)]), start=1
    ):
        short_file = WORK / "shorts" / str(selected.get("file", ""))
        if not short_file.is_file():
            print(f"Short file is missing ({short_file}); skipping this candidate.")
            continue

        try:
            clip_duration = float(selected.get("duration_seconds", 0))
        except (TypeError, ValueError):
            clip_duration = 0
        if clip_duration < 18 or clip_duration > 35:
            print(f"Short duration {clip_duration:.1f}s is outside 18–35s; skipping.")
            continue

        publish_time = (
            batch_short_time.astimezone(ZoneInfo("Asia/Dhaka"))
            if batch_short_time
            else (local_now + timedelta(days=day_offset)).replace(
                hour=8, minute=0, second=0, microsecond=0
            )
        )
        base_title = str(
            selected.get("title") or topic or "Everyday English"
        ).strip()
        short_title = base_title[:86].rstrip()
        if "#shorts" not in short_title.lower():
            short_title = (short_title + " #Shorts")[:100]

        description_parts = [
            "Learn one useful English idea in under a minute with Himel and Niha.",
            "Listen, repeat the phrase, and write your own example in the comments.",
        ]
        if episode_url:
            description_parts.append(f"Watch the full conversation: {episode_url}")
        hashtags = selected.get("hashtag_suggestions", [])
        if not isinstance(hashtags, list):
            hashtags = []
        hashtags = [
            str(tag).strip() for tag in hashtags
            if str(tag).strip().startswith("#")
        ][:4]
        if "#Shorts" not in hashtags:
            hashtags.insert(0, "#Shorts")
        description_parts.append(" ".join(dict.fromkeys(hashtags)))
        description = "\n\n".join(description_parts)

        body = {
            "snippet": {
                "title": short_title,
                "description": description[:4900],
                "categoryId": "27",
                "tags": [
                    "Two Takes Podcast", "English learning", "English conversation",
                    "spoken English", "English speaking practice", "Shorts",
                ],
            },
            "status": {
                "privacyStatus": "private",
                "publishAt": publish_time.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "selfDeclaredMadeForKids": False,
            },
        }

        try:
            print(
                f"Scheduling Short {short_number}/{len(day_offsets)}: {short_file.name} "
                f"for {publish_time.isoformat(timespec='minutes')} (Asia/Dhaka)"
            )
            response = yt.videos().insert(
                part="snippet,status",
                body=body,
                media_body=MediaFileUpload(
                    str(short_file),
                    mimetype="video/mp4",
                    chunksize=8 * 1024 * 1024,
                    resumable=True,
                ),
            ).execute(num_retries=5)
            video_id = response["id"]
            returned_status = response.get("status", {})
            expected_publish_at = body["status"]["publishAt"]
            if (
                returned_status.get("privacyStatus") != "private"
                or returned_status.get("publishAt") != expected_publish_at
            ):
                raise RuntimeError(
                    "YouTube accepted the Short but did not confirm the requested schedule. "
                    f"Returned status: {returned_status!r}"
                )
            result = {
                "video_id": video_id,
                "title": short_title,
                "topic": str(selected.get("topic") or topic)[:300],
                "kind": "Short",
                "link": f"https://youtube.com/shorts/{video_id}",
                "source_episode_title": str(selected.get("source_episode_title", ""))[:100],
                "scheduled_for": publish_time.isoformat(timespec="seconds"),
                "timezone": "Asia/Dhaka",
                "file": short_file.name,
            }
            results.append(result)
            (WORK / "youtube_shorts.json").write_text(
                json.dumps(results, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(f"Short scheduled: {result['link']}")
        except Exception as exc:
            # Preserve the actual YouTube API reason. The scheduler finalizer
            # uses uploadLimitExceeded/quotaExceeded to avoid same-day retries.
            root_cause = f"{type(exc).__name__}: {exc}"
            raw_content = getattr(exc, "content", b"")
            if isinstance(raw_content, bytes):
                raw_content = raw_content.decode("utf-8", errors="replace")
            if raw_content:
                try:
                    api_error = json.loads(raw_content).get("error", {})
                    reasons = [
                        str(item.get("reason", "")).strip()
                        for item in api_error.get("errors", [])
                        if isinstance(item, dict) and item.get("reason")
                    ]
                    api_message = str(api_error.get("message", "")).strip()
                    if reasons:
                        root_cause += "; API reason: " + ",".join(dict.fromkeys(reasons))
                    if api_message:
                        root_cause += "; API message: " + api_message
                except (TypeError, ValueError, json.JSONDecodeError):
                    # Do not print arbitrary raw response bodies; the exception
                    # message above remains available for diagnosis.
                    pass
            failure = {
                "attempted_at": datetime.now(timezone.utc).isoformat(),
                "publish_at": publish_time.isoformat(timespec="seconds"),
                "short_file": short_file.name,
                "error_type": type(exc).__name__,
                "error": root_cause[:1200],
            }
            (WORK / "youtube_shorts_failure.json").write_text(
                json.dumps(failure, ensure_ascii=False, indent=2) + "\\n",
                encoding="utf-8",
            )
            print("YOUTUBE_SHORT_SCHEDULE_FAILURE: " + root_cause)
            raise RuntimeError(
                f"Short candidate {day_offset} could not be scheduled. "
                f"Root cause: {root_cause}"
            ) from exc

    if len(results) != len(day_offsets):
        raise RuntimeError(
            f"Expected {len(day_offsets)} scheduled Short(s), but only {len(results)} succeeded."
        )
    print(f"Scheduled {len(results)} of {len(day_offsets)} Shorts allocated to this episode.")
    return results

def create_growth_pack(title, topic, script, hook):
    """Create upload/promotion assets without artificial engagement."""
    title_options = [title]
    title_file = WORK / "title_options.json"
    if title_file.exists():
        try:
            data = json.loads(title_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                title_options = [str(x).strip() for x in data if str(x).strip()][:3] or [title]
            elif isinstance(data, dict):
                raw = data.get("titles") or data.get("title_options") or []
                if isinstance(raw, list):
                    title_options = [str(x).strip() for x in raw if str(x).strip()][:3] or [title]
        except (json.JSONDecodeError, OSError):
            pass

    hashtags = ["#EnglishLearning", "#SpeakEnglish", "#EnglishSpeaking"]
    hashtag_file = WORK / "hashtags.json"
    if hashtag_file.exists():
        try:
            data = json.loads(hashtag_file.read_text(encoding="utf-8"))
            raw = data if isinstance(data, list) else (
                data.get("hashtags") or data.get("items") or []
            )
            if isinstance(raw, list):
                cleaned = []
                for item in raw:
                    tag = str(item).strip()
                    if tag and not tag.startswith("#"):
                        tag = "#" + re.sub(r"[^A-Za-z0-9_]", "", tag)
                    if tag and tag not in cleaned:
                        cleaned.append(tag)
                if cleaned:
                    hashtags = cleaned[:5]
        except (json.JSONDecodeError, OSError):
            pass

    lines = [line.strip() for line in script.splitlines() if line.strip()]
    short_candidates = []
    for line in lines:
        if len(line) >= 45 and len(line) <= 180:
            short_candidates.append(line)
    shorts = short_candidates[:5]

    # Build timestamped moments that are easy to repurpose as vertical Shorts.
    timed_shorts = []
    timing_path = WORK / "tts_segments.json"
    try:
        tts_segments = json.loads(timing_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        tts_segments = []

    turns = {}
    for segment in tts_segments:
        try:
            turn_id = int(segment.get("turn_index", -1))
            start = float(segment.get("start", 0))
            end = float(segment.get("end", 0))
        except (TypeError, ValueError):
            continue
        if turn_id < 0 or end <= start:
            continue
        if turn_id not in turns:
            turns[turn_id] = {
                "start": start,
                "end": end,
                "turn_type": str(segment.get("turn_type", "reaction")).lower(),
                "text": str(segment.get("text", "")).strip(),
            }
        else:
            turns[turn_id]["end"] = max(turns[turn_id]["end"], end)
            turns[turn_id]["text"] += " " + str(segment.get("text", "")).strip()

    total_audio_seconds = max(
        (float(item.get("end", 0) or 0) for item in tts_segments),
        default=0.0,
    )

    def clip_stamp(seconds):
        seconds = max(0, int(seconds))
        return f"{seconds // 60:02}:{seconds % 60:02}"

    priorities = [
        ("hook", "Strong opening hook"),
        ("language_tip", "One useful English phrase"),
        ("practice", "Quick speaking practice"),
        ("story", "A relatable real-life example"),
        ("question", "A question that starts a conversation"),
    ]
    used_starts = []
    for turn_type, label in priorities:
        match = next(
            (
                item for item in sorted(turns.values(), key=lambda x: x["start"])
                if item["turn_type"] == turn_type
                and all(abs(item["start"] - previous) >= 35 for previous in used_starts)
                and item["start"] < total_audio_seconds - 12
            ),
            None,
        )
        if not match:
            continue
        start_seconds = max(0, int(match["start"]))
        end_seconds = min(int(total_audio_seconds), start_seconds + 30)
        if end_seconds - start_seconds < 15:
            continue
        timed_shorts.append({
            "title": f"{label}: {title}",
            "start": clip_stamp(start_seconds),
            "end": clip_stamp(end_seconds),
            "start_seconds": start_seconds,
            "end_seconds": end_seconds,
            "spoken_hook": match["text"][:220],
            "recommended_format": "Vertical 9:16, 20–30 seconds, readable captions",
            "note": "Suggested excerpt from the final episode; review the clip before posting.",
        })
        used_starts.append(match["start"])
        if len(timed_shorts) >= 3:
            break

    chapter_path = WORK / "chapters.txt"
    try:
        chapter_lines = [
            line.strip()
            for line in chapter_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError:
        chapter_lines = []

    rendered_shorts = []
    shorts_manifest_path = WORK / "shorts" / "shorts_manifest.json"
    try:
        raw_manifest = json.loads(shorts_manifest_path.read_text(encoding="utf-8"))
        if isinstance(raw_manifest, list):
            rendered_shorts = [
                item for item in raw_manifest
                if isinstance(item, dict) and item.get("file")
            ][:3]
    except (OSError, json.JSONDecodeError):
        rendered_shorts = []

    pack = {
        "episode_title": title,
        "rendered_shorts": rendered_shorts,
        "title_options": title_options,
        "topic": topic,
        "hook": hook,
        "hashtags": hashtags,
        "shorts_ideas": timed_shorts or [
            {
                "hook": item,
                "source": "episode dialogue",
                "note": "Use only if this line matches the final rendered episode."
            }
            for item in shorts
        ],
        "chapters": chapter_lines,
        "pinned_comment": (
            "What part of this conversation was most useful for your English? "
            "Tell us one phrase you want to practice."
        ),
        "next_video_cta": (
            "If this conversation helped you, subscribe for the next "
            "English-learning episode from The Two Takes."
        ),
        "description": (
            f"{hook}\n\n"
            "A practical English-learning conversation with Himel and Niha.\\n\\n"
            f"Topic: {topic}\n\n"
            + ("CHAPTERS\n" + "\n".join(chapter_lines) + "\n\n" if len(chapter_lines) >= 3 else "")
            + "Question for you: Which phrase will you practise today? Share an example in the comments.\n\n"
            + " ".join(hashtags)
        ),
        "discovery_note": (
            "Keep titles accurate and concise. Use relevant hashtags only; "
            "do not rely on keyword stuffing or artificial engagement."
        )
    }

    (WORK / "growth_pack.json").write_text(
        json.dumps(pack, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    (WORK / "growth_pack.txt").write_text(
        "THE TWO TAKES — GROWTH PACK\n\n"
        f"Primary title: {title}\n\n"
        "Title options:\n" +
        "\n".join(f"- {x}" for x in title_options) +
        "\n\nHashtags:\n" +
        " ".join(hashtags) +
        "\n\nPinned comment:\n" +
        pack["pinned_comment"] +
        "\n\nNext-video CTA:\n" +
        pack["next_video_cta"] +
        "\n\nYouTube chapters:\n" +
        ("\n".join(chapter_lines) if chapter_lines else "No chapter markers available.") +
        "\n\nRendered Shorts files:\n" +
        ("\n".join(
            f"- {item.get('file')}: {item.get('title')} "
            f"({item.get('duration_seconds', 0):.1f}s)"
            for item in rendered_shorts
        ) if rendered_shorts else "No vertical Shorts were rendered; review the workflow artifact.") +
        "\n\nShorts candidate moments:\n" +
        "\n".join(
            f"- {item.get('title', item.get('hook', 'Clip'))} "
            f"[{item.get('start', 'check timing')}–{item.get('end', 'check timing')}]"
            for item in (timed_shorts or [{"hook": x} for x in shorts])
        ),
        encoding="utf-8"
    )

    print(f"Growth pack created: {WORK / 'growth_pack.json'}")


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 60)
    print("THE TWO TAKES — DAILY PODCAST BUILDER")
    print("=" * 60)

    print("\nSelecting a fresh English-learning situation using recent episode history...")
    title, topic, keywords, hook, thumbnail_text, script = make_episode()

    print("\nEpisode:")
    print(title)
    print(f"Topic: {topic}")
    print(f"Script length: {len(script.split())} words")

    (WORK / "script.txt").write_text(script, encoding="utf-8")

    print("\nGenerating AI voices...")
    wav = tts(script)

    secs = duration(wav)
    print(f"Audio duration: {secs / 60:.1f} minutes")

    if secs < 150 or secs > 210:
        print(
            "WARNING: Audio duration is outside the 150–210 second target range."
        )
        print("Continuing with generated result.")

    print("\nGenerating subtitles...")
    srt = make_srt(script, secs)

    print("\nGetting Pexels visuals...")
    clips = pexels_videos(keywords)

    print("\nRendering final video...")
    final = render_video(wav, clips, srt, title)
    print(f"Final video created: {final}")

    print("\nRunning free local production quality checks...")
    from episode_qc import create_report
    create_report(ROOT, script, wav, final, srt)

    # Create one vertical Short for the next scheduled Shorts slot.
    enable_shorts = os.environ.get("ENABLE_SHORTS", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }
    if enable_shorts:
        shorts_renderer = globals().get("render_shorts")
        if callable(shorts_renderer):
            try:
                shorts_manifest = shorts_renderer(wav, title, topic)
                print(f"Vertical Shorts ready for review: {len(shorts_manifest)}")
            except Exception as exc:
                print(f"Shorts rendering failed; continuing with the full episode: {exc}")
        else:
            print("Shorts renderer is not configured; continuing with the full episode.")
    else:
        print("Shorts are disabled (ENABLE_SHORTS=false); skipping vertical rendering.")

    print("\nCreating thumbnail...")
    thumb = make_thumbnail(title, topic, thumbnail_text)

    print("\nCreating growth pack...")
    create_growth_pack(title, topic, script, hook)

    print("\nUploading to YouTube...")
    youtube_upload(
        final,
        thumb,
        title,
        topic,
        script,
        hook,
        clips
    )

    if enable_shorts:
        print("\nScheduling one vertical Short for the next Shorts slot...")
        try:
            youtube_upload_one_short(topic)
        except Exception as exc:
            # The full episode is already uploaded; do not fail or repeat it because
            # an optional promotional Short failed.
            print(f"Short publishing failed; full episode remains published: {exc}")
    else:
        print("Short publishing skipped (ENABLE_SHORTS=false).")

    print("\n" + "=" * 60)
    print("EPISODE COMPLETE")
    print("=" * 60)


if __name__ == "__main__":
    main()
