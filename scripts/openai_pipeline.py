import os
import re
import json
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf
import requests
import sys

# Block stale over-sized matrix runs created by the old 22-pair batch plan.
# The current scheduler explicitly supplies BATCH_DAY_INDEX and is unaffected.
_batch_seed_guard = os.environ.get("BATCH_STORY_SEED", "").strip()
_batch_day_guard = os.environ.get("BATCH_DAY_INDEX", "").strip()
if _batch_seed_guard and not _batch_day_guard:
    _legacy_slot = re.match(r"^Episode\\s+(\\d+)\\s*:", _batch_seed_guard, flags=re.I)
    if _legacy_slot and int(_legacy_slot.group(1)) > 4:
        raise SystemExit(
            "Blocked stale oversized bulk job before rendering/uploading: "
            "only the first four daily episode pairs are allowed."
        )

import build_podcast as app
from kokoro import KPipeline

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
OPENAI_TEXT_MODEL = "gpt-5.6-luna"
OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"

KOKORO_HIMEL_VOICE = "am_eric"
KOKORO_NIHA_VOICE = "af_bella"
KOKORO_SAMPLE_RATE = 24000

HEADERS = {
    "Authorization": f"Bearer {OPENAI_API_KEY}",
    "Content-Type": "application/json",
} if OPENAI_API_KEY else {}

print("=== INITIALIZING KOKORO TTS ===")
KOKORO_PIPELINE = KPipeline(lang_code="a")
print("Kokoro pipeline initialized")
print(f"Himel voice: {KOKORO_HIMEL_VOICE}")
print(f"Niha voice: {KOKORO_NIHA_VOICE}")


def openai_generate(prompt):
    """Use Gemini by default; only call the potentially paid OpenAI API when opted in."""
    use_openai = os.environ.get("USE_OPENAI_FOR_SCRIPT", "").strip().lower() in {
        "1", "true", "yes", "on"
    }
    if not OPENAI_API_KEY or not use_openai:
        print("Free-first mode: using configured Gemini text generation.")
        return app.gemini_generate(prompt, temperature=0.8)

    payload = {
        "model": OPENAI_TEXT_MODEL,
        "input": prompt,
        "max_output_tokens": 9000,
    }
    last_error = None

    for attempt in range(1, 4):
        print(f"OpenAI {OPENAI_TEXT_MODEL} attempt {attempt}/3...")
        try:
            r = requests.post(
                OPENAI_RESPONSES_URL,
                headers=HEADERS,
                json=payload,
                timeout=(30, 240),
            )
        except requests.RequestException as exc:
            last_error = str(exc)
            if attempt < 3:
                continue
            print("OpenAI network failed; falling back to Gemini.")
            return app.gemini_generate(prompt, temperature=0.8)

        if r.status_code >= 400:
            body = r.text[:1500]
            last_error = f"HTTP {r.status_code}: {body}"

            # A depleted OpenAI balance is a provider/account problem, not a
            # content problem. Do not waste three retries; use the Gemini key
            # already required by the production pipeline.
            if r.status_code == 429 and any(
                marker in body.lower()
                for marker in (
                    "insufficient_quota",
                    "credit_balance_exhausted",
                    "no credits remaining",
                )
            ):
                print("OpenAI credits exhausted; falling back to Gemini.")
                return app.gemini_generate(prompt, temperature=0.8)

            if r.status_code in {401, 403, 404}:
                print(
                    f"OpenAI unavailable (HTTP {r.status_code}); "
                    "falling back to Gemini."
                )
                return app.gemini_generate(prompt, temperature=0.8)

            if r.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                print("Temporary OpenAI error; retrying...")
                continue

            print("OpenAI generation failed; falling back to Gemini.")
            return app.gemini_generate(prompt, temperature=0.8)

        data = r.json()
        text = data.get("output_text", "")
        if not text:
            chunks = []
            for item in data.get("output", []):
                for content in item.get("content", []):
                    if content.get("type") == "output_text" and content.get("text"):
                        chunks.append(content["text"])
            text = "\n".join(chunks)

        if text.strip():
            return text.strip()

        last_error = "OpenAI returned an empty script response"

    print(f"OpenAI generation failed: {last_error}; falling back to Gemini.")
    return app.gemini_generate(prompt, temperature=0.8)

def parse_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                obj = json.loads(text[start:end + 1])
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def speaker_line(item):
    if not isinstance(item, dict):
        return ""
    speaker = str(item.get("speaker", "")).strip().lower()
    spoken = str(item.get("text", "")).strip()
    if speaker not in {"himel", "niha"} or not spoken:
        return ""
    return ("Himel: " if speaker == "himel" else "Niha: ") + spoken


def extract_dialogue(raw):
    obj = parse_json(raw)
    if isinstance(obj, dict):
        dialogue = obj.get("dialogue", obj.get("script", []))
        if isinstance(dialogue, list):
            lines = [speaker_line(item) for item in dialogue]
            lines = [line for line in lines if line]
            if lines:
                return "\n".join(lines)
    lines = []
    for raw_line in raw.splitlines():
        m = re.match(r"^\s*(Himel|Niha)\s*:\s*(.+)$", raw_line, flags=re.I)
        if m:
            speaker = "Himel" if m.group(1).lower() == "himel" else "Niha"
            lines.append(f"{speaker}: {m.group(2).strip()}")
    return "\n".join(lines).strip()



def load_recent_content():
    try:
        from content_guard import load_history
        return load_history(app.ROOT)
    except Exception as exc:
        print(f"Content history unavailable: {exc}")
        return []


def recent_content_context(limit=20):
    try:
        from content_guard import recent_context
        return recent_context(app.ROOT, limit=limit)
    except Exception:
        return "(No prior published content is recorded yet.)"


def youtube_demand_snapshot():
    """Use a small YouTube search sample to steer topic selection toward active demand.
    This is a directional signal, not a guarantee of views.
    """
    try:
        from datetime import datetime, timedelta, timezone
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build

        # Search/read-only discovery needs a read-scoped credential. The
        # upload token may have only youtube.upload and then fails invalid_scope.
        # Topic research requires a separately authorized read-only token.
        # Never reuse the upload-only OAuth credentials for YouTube search.
        demand_client_id = os.environ.get("YOUTUBE_ANALYTICS_CLIENT_ID", "").strip()
        demand_client_secret = os.environ.get("YOUTUBE_ANALYTICS_CLIENT_SECRET", "").strip()
        demand_refresh = os.environ.get("YOUTUBE_ANALYTICS_REFRESH_TOKEN", "").strip()
        if not all([demand_client_id, demand_client_secret, demand_refresh]):
            return []

        creds = Credentials(
            None,
            refresh_token=demand_refresh,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=demand_client_id,
            client_secret=demand_client_secret,
            scopes=["https://www.googleapis.com/auth/youtube.readonly"],
        )
        creds.refresh(Request())
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

        published_after = (
            datetime.now(timezone.utc) - timedelta(days=180)
        ).isoformat().replace("+00:00", "Z")

        queries = [
            "learn English speaking",
            "English conversation practice",
            "speak English naturally",
        ]

        rows = []
        for query in queries:
            search = yt.search().list(
                part="snippet",
                q=query,
                type="video",
                order="viewCount",
                maxResults=5,
                publishedAfter=published_after,
                relevanceLanguage="en",
            ).execute()

            ids = [
                item.get("id", {}).get("videoId")
                for item in search.get("items", [])
                if item.get("id", {}).get("videoId")
            ]
            if not ids:
                continue

            stats = yt.videos().list(
                part="snippet,statistics",
                id=",".join(ids),
            ).execute()

            for item in stats.get("items", []):
                title = item.get("snippet", {}).get("title", "").strip()
                views = int(
                    item.get("statistics", {}).get("viewCount", 0) or 0
                )
                if title:
                    rows.append({
                        "query": query,
                        "title": title,
                        "views": views,
                    })

        rows.sort(key=lambda x: x["views"], reverse=True)
        return rows[:10]

    except Exception as exc:
        print(f"YouTube demand snapshot skipped: {exc}")
        return []


def format_demand(rows):
    if not rows:
        return "(No demand snapshot available; rely on topic quality and audience fit.)"
    return "\n".join(
        f"- {row['query']}: {row['title']} ({row['views']:,} views)"
        for row in rows
    )



def audience_profile_context():
    path = app.ROOT / "data" / "youtube_audience_insights.json"
    if not path.exists():
        return "(No processed YouTube audience profile is available yet.)"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        parts = [f"Analytics window: {data.get('window', 'unknown')}"]
        countries = data.get("countries", [])
        if countries:
            parts.append("Top countries by views: " + ", ".join(
                f"{x.get('country')} ({x.get('views', 0):,})" for x in countries[:7]
            ))
        traffic = data.get("traffic_sources", [])
        if traffic:
            parts.append("Top traffic sources: " + ", ".join(
                f"{x.get('source')} ({x.get('views', 0):,})" for x in traffic[:7]
            ))
        age_gender = data.get("age_gender", [])
        if age_gender:
            parts.append("Largest reported audience groups: " + ", ".join(
                f"{x.get('age_group')} {x.get('gender')} ({x.get('viewer_percentage', 0):.1f}%)"
                for x in age_gender[:7]
            ))
        return "\n".join(parts)
    except Exception as exc:
        return f"(Audience profile could not be read: {exc})"


def make_episode(news=None):
    # Evergreen, searchable English-learning promises only. News is deliberately
    # excluded so the channel has one clear audience and repeatable format.
    fallback_topic_bank = [
        # Ordered four-week test slate: practical real-life situations, with listening
        # challenges interleaved so the format does not become repetitive.
        "How to Leave a Clear Voice Message in English",
        "Can You Understand an Airport Announcement in English? A2 Listening Test",
        "How to Make an Appointment by Phone in English",
        "How to Ask for Directions and Confirm the Route",
        "How to Return an Item to a Shop Politely",
        "Can You Understand a Hotel Check-In? A2 Listening Test",
        "How to Invite a Friend and Agree on a Time",
        "How to Explain That You Are Running Late",
        "Can You Follow a Bus Station Conversation? A2 Listening Test",
        "How to Ask a Neighbour for a Small Favour",
        "How to Describe a Simple Problem to a Doctor in English",
        "Can You Understand a Fast Shop Conversation? A2 Listening Test",
        "How to Ask for a Recommendation in a Bookshop",
        "How to Ask for a Different Size in a Clothing Shop",
        "How to Give a Friendly Compliment and Reply",
        "How to Explain a Small Mistake and Apologise",
        "How to Respond When Someone Changes the Plan",
        "How to Make a Simple Suggestion in English",
        "How to Ask Hotel Staff for Help in English",
        "How to Confirm Important Details Before You Leave",
        "How to Tell Someone You Need More Time",
        "How to Talk About a Film You Just Watched",
        "How to Change a Meeting Time Politely",
        "Listen and Answer: Someone Gives You New Directions",
        "How to Ask Someone to Repeat a Street Address Slowly",
        "How to Spell Your Name Clearly During a Phone Call",
        "How to Explain That a Phone Call Was Disconnected",
        "Can You Understand a Train Platform Change Announcement?",
        "How to Ask for a Quiet Table at a Busy Restaurant",
        "How to Tell a Server Your Order Is Incorrect Politely",
        "How to Check Whether a Meal Contains a Specific Ingredient",
        "How to Ask a Hotel to Fix the Room Wi-Fi",
        "How to Request Luggage Storage Before Check-In",
        "How to Report a Lost Item on a Train",
        "How to Ask Whether a Local Bus Stops Near a Landmark",
        "How to Request an Extension for a Work or Study Deadline",
        "How to Tell a Friend You Need to Leave an Event Early",
        "How to Decline a Weekend Invitation Politely",
        "How to Ask a Neighbour to Turn Down Loud Music",
        "How to Explain a Wrong Name on a Hotel Booking",
        "How to Ask About a Product Repair Warranty",
        "How to Reschedule a Delivery When Nobody Is Home",
        "How to Give Clear Delivery Instructions to a Driver",
        "Can You Follow a Customer-Service Call About a Damaged Parcel?",
        "How to Ask for a Different Seat at a Cinema",
        "How to Borrow a Charger and Return It the Same Day",
        "How to Make a Polite Request During a Group Project",
        "How to Ask Someone to Wait While You Check a Detail",
        "How to Explain That a Parcel Was Left at the Wrong Door",
        "How to Use a Self-Service Check-In Kiosk at an Airport",
        "How to Ask for Feedback After a Job Interview",
        "How to Ask a Roommate to Share Household Tasks",
        "How to Explain a Change of Address to a Service Provider",
        "How to Ask a Bank Clerk to Explain a Form",
        "Can You Return an Item Without a Receipt? English Practice",
        "How to Ask a Receptionist to Call You When It Is Your Turn",
        "How to Give Directions Inside a Large Office Building",
        "Can You Understand a Restaurant Reservation Mix-Up?",
        "How to Explain That You Have Arrived at the Wrong Entrance",
        "How to Ask a Shop Assistant to Check Stock in Another Branch",
        "How to Ask a Colleague to Clarify One Part of a Request",
        "How to Tell a Group You Have Not Read the Shared Document Yet",
        "How to Ask for a Written Confirmation After a Phone Call",
        "How to Explain That You Need a Moment to Find the Right Words",
        "How to Ask a Service Desk to Update Your Contact Details",
        "How to Politely Correct Someone Who Mispronounces Your Name",
        "How to Ask a Host Where to Put Your Coat and Bag",
        "How to Check Whether a Public Place Has Free Wi-Fi",
        "Can You Understand a Short Announcement in a Shopping Centre?",
        "How to Ask a Colleague to Take Over One Small Task",
        "How to Explain That You Cannot Open an Email Attachment",
        "How to Ask for the Next Available Appointment Slot",
        "How to Tell a Taxi Driver the Best Place to Stop",
        "How to Ask a Friend to Confirm the Meeting Point",
    ]

    current_stories = []
    seen_story_keys = set()
    for item in news or []:
        if not isinstance(item, dict):
            continue
        headline = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
        source = re.sub(r"\s+", " ", str(item.get("source") or "")).strip()
        pub_date = re.sub(r"\s+", " ", str(item.get("pubDate") or "")).strip()
        if len(headline) < 15 or len(headline) > 180:
            continue
        story_key = re.sub(r"[^a-z0-9]+", " ", headline.lower()).strip()
        if not story_key or story_key in seen_story_keys:
            continue
        seen_story_keys.add(story_key)
        current_stories.append({
            "title": headline,
            "source": source,
            "pubDate": pub_date,
        })
        if len(current_stories) >= 12:
            break

    trend_context = "(Disabled: this channel now covers practical English learning only.)"
    batch_story_seed = os.environ.get("BATCH_STORY_SEED", "").strip()
    # A batch seed is a preference, not the only available topic. If that seed
    # overlaps a recent episode, continue with unused fallback ideas instead
    # of failing the entire scheduled slot.
    topic_bank = ([batch_story_seed] if batch_story_seed else []) + fallback_topic_bank
    if batch_story_seed:
        print(f"BULK_STORY_SEED_ACTIVE: {batch_story_seed[:180]}")

    recent_context = recent_content_context(20)
    demand_rows = youtube_demand_snapshot()
    demand_context = format_demand(demand_rows)
    audience_context = audience_profile_context()

    prompt = f"""
You are the lead writer for TWO TAKES PODCAST: Real English for Real-Life Situations. It is a practical, story-driven English speaking and listening show for A2-B1 learners.

CHANNEL POSITIONING — KEEP THIS DISTINCT:
- Help learners handle a specific real-world speaking or listening problem, not study generic textbook English.
- Core pillars: Real-Life Speaking (40%), Listening Challenges (30%), Natural English (20%), and Story-Based Learning (10%). These are editorial priorities, not performance claims.
- Use repeatable formats where suitable: Real Talk (role-play a real situation), Listen First, Answer Next (a short comprehension challenge), and What Would You Say? (a clear response challenge).
- Every episode needs one relatable situation, one clear learner problem, and one practical payoff that viewers can use immediately.
- Reject broad concepts such as “improve your English” when a more specific situation can be taught.

REFERENCE FORMAT: SPEAK ENGLISH WITH CLASS / ENGLISH-LEARNING PODCAST GENRE — ADAPT THE FORMAT, KEEP EVERYTHING ORIGINAL
- Recreate the same broad viewer experience: a calm, friendly English-learning podcast built around natural conversation, relatable life topics, vocabulary teaching, and speaking practice.
- Do NOT copy their scripts, exact wording, recurring catchphrases, episode titles, thumbnail artwork, logos, characters, or distinctive branding. Two Takes Podcast must remain original.
- OPENING: begin inside a specific real-life moment with an actual line someone might say. Avoid generic "Have you ever..." openings. Make the first spoken line the hook, then move directly into the problem and useful response.
- NO INTRO: do not greet or welcome viewers, introduce the hosts or channel, announce the episode, or insert an opening music sting. No spoken branding before the conversation.
- MAIN CONVERSATION: Himel and Niha should feel like real friends/teachers talking about one continuous topic. Use personal examples, questions, follow-up questions, light disagreement, clarification, and natural reactions. Do not read a lecture.
- LESSON ARCHITECTURE: Hook -> real conversation -> phrase tour -> speaking/shadowing practice -> recap -> concise sign-off.
- MAIN DISCUSSION: aim for 0:25–1:05, using one concise real-life example, follow-up questions, gentle disagreement, clarification and natural reactions. Do not let a personal story delay the lesson.
- TRANSITION: the production system supplies the short instrumental interlude automatically; do not add a host line saying "music plays".
- PHRASE TOUR: teach 3–5 useful everyday phrases/words. Mark explanation turns "language_tip"; explain each meaning simply and give a natural example.
- SPEAKING PRACTICE: include 3–5 practical model phrases with short repeat invitations. Keep each model phrase and its invitation in separate "practice" turns.
- QUICK TIP: include one memorable rule or common mistake near the end.
- OUTRO: finish with a brief recap marked "recap", then a friendly sign-off and one specific comment question marked "outro". The production system adds 7 seconds of instrumental fade-out after the final spoken line.
- Target about 3 minutes total, including short practice pauses and the 7-second music tail. Aim for 135–150 spoken words per minute; keep every section concise.
- PACING: natural conversational English at a comfortable everyday speed, not slow or sleepy. Vary energy with the moment: lively curiosity, relaxed storytelling, quick reactions, thoughtful pauses, and encouraging practice. Change the conversational focus every 45-90 seconds with a new example, question, mini-story, phrase, or practice task.
- OUTRO: give a short recap of the main lesson and useful language, then a natural practice/subscribe invitation. Never use a long generic outro.
- VISUALS: preserve the single wide two-host composition throughout; do not use camera cuts, close-ups, or alternate host shots. Use the renderer's changing section labels, speaker-positioned captions, and gold-highlighted target vocabulary to make each learning beat visually clear. Keep the frame uncluttered and never claim B-roll or animation that the renderer does not create.
- Keep the actual vocabulary, stories, examples, dialogue, and packaging newly generated for Two Takes Podcast.

ONE CONCRETE PROMISE — REQUIRED BEFORE WRITING:
- State one specific, useful learner outcome in the JSON field "promise", in one short sentence: "By the end of this, you'll be able to ____."
- Every episode must answer one specific question an English learner would search for, such as what to say when they do not understand, how to recover when they forget a word, how to disagree politely, or how to handle an everyday phone call.
- Prefer titles that name an uncomfortable or recognizable moment, then promise a useful response. Avoid vague self-improvement language.
- If the promise cannot be stated clearly in one line, reject the idea and choose a more concrete learner task.
- This channel is ONLY about learning and practising English. Never create episodes about AI, technology, current affairs, politics, gaming, or unrelated news.
- Ignore all supplied news headlines. Choose only from the English-learning topic bank and make the episode useful even if the viewer never saw a news story.

Audience:
A2-B1 English learners worldwide, especially learners who understand basic English but struggle to respond naturally, follow fast everyday speech, or keep conversations going.

Hosts:
Himel — a friendly, curious young man with quick timing, gentle dry humor, honest reactions, and the confidence to admit when he is wrong. He sounds like a real person, not a presenter reading a lesson.
Niha — warm, perceptive, expressive, and quietly witty. She notices small details, asks sharp follow-up questions, sometimes playfully challenges Himel, and can show real excitement or empathy without becoming theatrical.

NATURAL HUMAN PERFORMANCE (IMPORTANT):
- Write for the ear, not for an essay. Use contractions, varied sentence lengths, specific everyday details, and the occasional short sentence or unfinished thought where a real speaker would use one.
- Make each reply respond to the exact thought before it. Hosts should remember details from each other's mini-stories, ask genuine follow-up questions, disagree gently sometimes, and change their minds when persuaded.
- Give the conversation an emotional shape: curiosity at the start, discovery or a small surprise in the middle, then warmth and confidence near the end. Let the topic determine the feeling.
- Add a few small, specific, kind moments of humor across the whole episode. Do not force a joke into every turn. Let the other host react naturally when a joke lands.
- Avoid repetitive “That's interesting,” “Exactly,” “Absolutely,” fake enthusiasm, constant praise, generic laughter, motivational slogans, repeated summaries, and perfectly balanced textbook exchanges.
- Do not make every sentence a complete polished explanation. Use natural spoken transitions, short reactions, occasional gentle teasing, and realistic pauses shown with normal punctuation. Do not write stage directions such as [laughs], [smiles], or [excited].
- Make Himel and Niha sound distinct in word choice and conversational habits, while keeping both easy for A2-B1 learners to understand.
- For every dialogue item, add a non-spoken "delivery" label chosen from: warm, curious, amused, surprised, thoughtful, reassuring, excited, emphatic, calm, playful, neutral. Choose the feeling that genuinely fits that line; do not label everything warm or neutral. This label guides subtle speaking pace only and must never appear in the spoken text.

DO NOT reuse any topic that appears in RECENTLY PUBLISHED CONTENT below.
RECENTLY PUBLISHED CONTENT:
{recent_context}

DIRECTIONAL YOUTUBE DEMAND SNAPSHOT:
{demand_context}

NEWS INPUT (intentionally ignored):
{trend_context}

ENGLISH-LEARNING TOPIC BANK:
{chr(10).join('- ' + x for x in topic_bank)}

Use the audience profile and YouTube demand snapshot as directional signals, not guarantees. Prefer a concrete beginner-friendly task with clear search intent and practical value. Avoid topics substantially overlapping recent uploads.

TITLE/PACKAGING RULES:
- Produce 3 distinct title options built around the promised learner outcome and exact situation, not a vague subject.
- Lead with the concrete promise or searchable learner question. Examples: "What to Say When You Don't Understand", "How to Keep a Conversation Going", "How to Disagree Politely in English".
- Keep titles under 60 characters where possible; never sacrifice clarity or truth just to meet the limit.
- Never use the word "topic" in a title. Avoid abstract titles such as "Improve Communication" when a concrete task can be named.
- Put the main searchable phrase near the beginning. Use natural English; do not stuff keywords.
- Do not start the title with "Two Takes Podcast" or use episode numbers.
- Make all titles accurate, specific, and useful; no misleading clickbait.
- One title should be directly searchable, one should sound like a natural practice session, and one should combine search clarity with curiosity. Avoid starting every episode with "How to"; vary the title angle while keeping the exact learner situation clear.
- Choose the strongest primary title as "title".
- Produce "thumbnail_text" with only 2–4 short words, different wording from the full title when possible.
- Thumbnail text must be truthful to the actual episode.

CONTENT / RETENTION RULES:
- Write an original 400–420 word two-host script, aiming for approximately 2:45–3:15 total runtime including practice pauses and the musical tail. Keep language at A2–B1: short sentences, familiar words, and explain any necessary idiom.
- First 12 seconds: show the exact problem in a specific situation, then give the concrete one-sentence promise: "By the end of this, you'll be able to ____." No generic rhetorical question, welcome, channel intro, episode announcement, or opening sting. By 20 seconds, the viewer must hear the first useful phrase or attempt the listening task.
- Follow this timed teaching structure: Hook and promise (0:00–0:12); immediate model/example or first listening challenge (0:12–0:30); focused real-life dialogue (0:30–1:10); teach 3 useful phrases with simple meanings and natural examples (1:10–2:05); repeat with us (2:05–2:40); final 20 seconds: one quick recap and one easy comment question. Keep the total finished video near 3 minutes.
- The hosts should model one realistic everyday situation and show the target language in context before explaining it. Do not turn the episode into a lecture. Start the first example immediately after the promise; no long anecdote or background setup.
- For every listening-challenge episode, play the first short listening sample and ask the viewer to answer within the first 20 seconds. Do not explain the challenge for a minute before letting the viewer try it.
- For every role-play episode, demonstrate a useful line within the first 30 seconds. The viewer should receive a practical result before the one-minute mark.
- Teach 3–5 key phrases, not six by default. Reuse the same phrases naturally in the model dialogue, explanations, and repetition practice.
- In repetition practice, put each model phrase and its repeat invitation in separate short dialogue turns. The renderer inserts a real 2.5-second silent response gap after each practice turn. Do not write stage directions or pretend spoken words are silence.
- Return the 3–5 exact target phrases in the "target_phrases" JSON array. Every target phrase must appear verbatim in the spoken dialogue and be short enough to highlight in captions.
- Keep each target phrase short and clear enough to work as an on-screen caption in a vertical Short. The existing video renderer displays speaker-aligned captions; do not add a separate screen_text field unless the renderer is updated to use it.
- The final practice task must tell viewers exactly what to say aloud or type in the comments. Ask one direct, easy-to-answer question.
- Make Himel and Niha react to each other frequently. Most turns should be 1–3 sentences, with natural follow-up questions, clarification, small personal examples, and gentle humor.
- Use clear turn_type labels: hook, question, story, reaction, follow_up, clarification, language_tip, practice, recap, and outro. The first dialogue item must be "hook"; include several language_tip and practice turns; include at least one recap and one final outro turn.
- Do not pad the episode just to reach a length target. Keep the title and thumbnail promise aligned with the actual lesson.
- Avoid repetitive openings and outro lines. Do not use copied scripts or invented research. No stage directions in spoken dialogue.

DISCOVERY METADATA:
- Return 3–6 natural search phrases based on the actual topic.
- Return 3–5 relevant hashtags.
- The description hook should clearly explain the viewer benefit in one sentence.

RETURN ONLY VALID JSON:
{{
  "title": "...",
  "title_options": ["...", "...", "..."],
  "promise": "By the end of this, you'll be able to ...",
  "thumbnail_text": "...",
  "topic": "...",
  "visual_keywords": ["...", "...", "...", "...", "..."],
  "search_phrases": ["...", "...", "..."],
  "hashtags": ["#...", "#...", "#..."],
  "description_hook": "...",
  "target_phrases": ["exact phrase one", "exact phrase two", "exact phrase three"],
  "dialogue": [
    {{"speaker": "Himel", "turn_type": "hook", "delivery": "curious", "text": "..."}},
    {{"speaker": "Niha", "turn_type": "reaction", "delivery": "amused", "text": "..."}}
  ]
}}
"""

    from content_guard import is_duplicate, normalize_text

    # Filter exact and semantically similar topics BEFORE asking the model.
    # This avoids wasting generation attempts on subjects already covered.
    recent_normalized = normalize_text(recent_context)
    fresh_topics = []
    for candidate in topic_bank:
        if normalize_text(candidate) in recent_normalized:
            continue
        duplicate_topic, duplicate_reason = is_duplicate(
            app.ROOT, "", candidate, ""
        )
        if duplicate_topic:
            print(
                f"Skipping previously covered topic: {candidate} "
                f"({duplicate_reason})"
            )
            continue
        fresh_topics.append(candidate)

    if not fresh_topics:
        raise RuntimeError(
            "The unused topic slate is exhausted. Add new distinct ideas to "
            "fallback_topic_bank before the next scheduled episode."
        )

    last_problem = None

    for generation_attempt in range(1, 5):
        forced_topic = fresh_topics[(generation_attempt - 1) % len(fresh_topics)]
        print(
            f"Generating fresh episode {generation_attempt}/4 "
            f"with duplicate protection..."
        )

        attempt_prompt = prompt + f"""

MANDATORY TOPIC FOR THIS ATTEMPT:
{forced_topic}

You must build the entire episode around this topic.
Set the JSON "topic" to this topic or a very close natural wording.
Do not switch to another topic.
"""
        if generation_attempt > 1:
            attempt_prompt += f"""

REGENERATION REQUIREMENT:
The previous draft failed validation. Keep the mandatory topic above,
but make the dialogue structurally different and fully valid.
Do not reuse any previously published topic/title.
"""

        raw = openai_generate(attempt_prompt)
        obj = parse_json(raw) or {}
        script = extract_dialogue(raw)
        word_count = len(script.split())

        # Gemini can return a structurally sound but undersized first draft.
        # Ask it to expand that same episode before discarding the topic and
        # spending another generation attempt. This preserves the topic and
        # improves reliability without opting into a paid provider.
        draft_dialogue = obj.get("dialogue", []) if isinstance(obj, dict) else []
        draft_turn_count = sum(
            1 for item in draft_dialogue
            if isinstance(item, dict)
            and str(item.get("speaker", "")).strip().lower() in {"himel", "niha"}
            and str(item.get("text", "")).strip()
        ) if isinstance(draft_dialogue, list) else 0

        if (
            script
            and (word_count < 390 or draft_turn_count < 20)
            and isinstance(obj, dict)
            and isinstance(obj.get("dialogue"), list)
        ):
            # Retry expansion on the best available draft. One weak expansion
            # should not discard an otherwise valid episode topic.
            for expansion_attempt in range(1, 7):
                if word_count >= 400 and draft_turn_count >= 20:
                    break
                print(
                    f"Short draft ({word_count} words); expansion "
                    f"{expansion_attempt}/6..."
                )
                expansion_prompt = f"""
Rewrite and expand the podcast draft below. Return ONLY valid JSON, using
the exact same top-level field names and dialogue item structure.

MANDATORY TOPIC: {forced_topic}
TARGET: 390–410 words in spoken dialogue. HARD MAXIMUM: 420 words.
The current draft has {word_count} spoken words and {draft_turn_count} dialogue turns.
Your primary task is STRUCTURAL REPAIR: create 22–28 concise dialogue turns by
splitting long host speeches into natural question/answer, reaction, clarification,
and follow-up exchanges. Do not simply add paragraphs or inflate word count.
Keep each turn to 1–2 short sentences, usually 8–22 words. Alternate Himel and
Niha naturally; no more than two consecutive turns by one host.
The current draft is below the required length. Add at least
{max(55, 390 - word_count + 20)} NEW spoken words of useful, specific content.
Do not claim completion unless the revised script is 390–410 words.
Do not remove useful existing content. Keep at least 20 valid turns.
If the draft already has 20+ turns, preserve them and add concise exchanges.

Keep Himel and Niha conversational, warm, witty, and distinct.
Preserve the flow: hook, direct-to-topic conversation, 3–5 useful
phrases with simple meanings and examples, a practical tip, 3–5 short
shadowing/practice patterns, recap, one specific comment question,
and concise sign-off.
No more than three consecutive turns by the same host.
Keep the first turn as "hook", no welcome/intro turn, at least three
"language_tip" turns, at least three "practice" turns, one "recap",
and finish with "outro". Topic and metadata must remain accurate.
Do not invent facts, statistics, citations, or research.

CURRENT DRAFT JSON:
{json.dumps(obj, ensure_ascii=False)}
"""
                try:
                    expanded_raw = openai_generate(expansion_prompt)
                    expanded_obj = parse_json(expanded_raw)
                    expanded_script = extract_dialogue(expanded_raw)
                    expanded_word_count = len(expanded_script.split())
                    expanded_dialogue = (
                        expanded_obj.get("dialogue", [])
                        if isinstance(expanded_obj, dict) else []
                    )
                    expanded_turn_count = sum(
                        1 for item in expanded_dialogue
                        if isinstance(item, dict)
                        and str(item.get("speaker", "")).strip().lower()
                        in {"himel", "niha"}
                        and str(item.get("text", "")).strip()
                    ) if isinstance(expanded_dialogue, list) else 0
                    # Keep the candidate that makes the strongest progress
                    # toward BOTH constraints. A structurally improved draft
                    # must not be discarded merely because its word count fell
                    # slightly while remaining within the accepted range.
                    current_score = (
                        min(word_count, 420) * 3
                        + min(draft_turn_count, 20) * 10
                        - max(0, 380 - word_count) * 3
                    )
                    expanded_score = (
                        min(expanded_word_count, 420) * 3
                        + min(expanded_turn_count, 20) * 10
                        - max(0, 380 - expanded_word_count) * 3
                    )
                    if (
                        isinstance(expanded_obj, dict)
                        and expanded_script
                        and expanded_score > current_score
                        and expanded_word_count <= 420
                    ):
                        raw = expanded_raw
                        obj = expanded_obj
                        script = expanded_script
                        word_count = expanded_word_count
                        draft_turn_count = expanded_turn_count
                        print(
                            f"Improved draft: {word_count} words "
                            f"across {draft_turn_count} turns"
                        )
                    else:
                        print("Expansion did not improve the combined word/turn score.")
                except Exception as exc:
                    print(f"Draft expansion attempt failed safely: {exc}")

        if not script or word_count < 380 or word_count > 420:
            last_problem = f"dialogue length outside 380–420 words ({word_count} words)"
            print(last_problem)
            continue

        dialogue_obj = obj.get("dialogue", []) if isinstance(obj, dict) else []
        valid_types = {
            "hook", "question", "story", "reaction", "follow_up",
            "clarification", "language_tip", "practice", "recap", "outro"
        }

        beats = []
        if isinstance(dialogue_obj, list):
            for item in dialogue_obj:
                if not isinstance(item, dict):
                    continue
                speaker = str(item.get("speaker", "")).strip().title()
                text_value = str(item.get("text", "")).strip()
                turn_type = str(
                    item.get("turn_type", "reaction")
                ).strip().lower()

                if speaker in {"Himel", "Niha"} and text_value:
                    if turn_type not in valid_types:
                        turn_type = "reaction"
                    delivery = str(item.get("delivery", "neutral")).strip().lower()
                    valid_deliveries = {
                        "warm", "curious", "amused", "surprised", "thoughtful",
                        "reassuring", "excited", "emphatic", "calm", "playful", "neutral",
                    }
                    if delivery not in valid_deliveries:
                        delivery = "neutral"
                    beats.append({
                        "turn_index": len(beats),
                        "speaker": speaker,
                        "text": text_value,
                        "turn_type": turn_type,
                        "delivery": delivery,
                    })

        turn_types = [beat["turn_type"] for beat in beats]
        first_three_turns = " ".join(beat["text"] for beat in beats[:3])
        unwanted_intro = re.compile(
            r"\b(?:welcome\s+(?:back\s+)?(?:to|everyone|everybody)|"
            r"this\s+is\s+(?:the\s+)?two\s+takes\s+podcast|"
            r"you['’]re\s+listening\s+to|on\s+today['’]s\s+episode|"
            r"my\s+name\s+is\s+(?:himel|niha)|i['’]m\s+(?:himel|niha))\b",
            re.I,
        )
        required_structure_ok = (
            bool(beats)
            and turn_types[0] == "hook"
            and "welcome" not in turn_types[:5]
            and turn_types.count("language_tip") >= 3
            and turn_types.count("practice") >= 3
            and "recap" in turn_types
            and turn_types[-1] == "outro"
            and not unwanted_intro.search(first_three_turns)
        )
        if not required_structure_ok:
            last_problem = "episode is missing the direct hook/phrase/practice/recap/outro structure or contains an unwanted intro"
            print(last_problem)
            continue

        if len(beats) < 20 or len(beats) > 60:
            last_problem = f"dialogue turn count outside 20–60 ({len(beats)})"
            print(last_problem)
            continue

        # Local, free heuristic review. It reports repetition, turn balance,
        # sentence length and conversational interaction without a paid API.
        from dialogue_qc import evaluate_dialogue, write_report
        dialogue_qc_report = evaluate_dialogue(beats)
        write_report(app.WORK, dialogue_qc_report)

        same_speaker_run = 0
        previous_speaker = None
        max_turn_words = 0

        for beat in beats:
            speaker = beat["speaker"]
            max_turn_words = max(
                max_turn_words,
                len(beat["text"].split())
            )
            same_speaker_run = (
                same_speaker_run + 1
                if speaker == previous_speaker
                else 1
            )
            previous_speaker = speaker

            if same_speaker_run > 3:
                last_problem = "too many consecutive turns by one host"
                print(last_problem)
                break
        else:
            if max_turn_words > 95:
                last_problem = "an individual turn is too long"
                print(last_problem)
            else:
                title = (
                    str(obj.get("title", "")).strip()
                    or "Speak English More Naturally"
                )
                topic = str(obj.get("topic", "")).strip() or forced_topic

                # If the model ignored the mandatory topic, reject this draft
                # before the duplicate guard and move to the next deterministic topic.
                forced_tokens = set(normalize_text(forced_topic).split())
                generated_tokens = set(normalize_text(topic).split())
                if (
                    forced_tokens
                    and generated_tokens
                    and len(forced_tokens & generated_tokens) / max(1, min(len(forced_tokens), len(generated_tokens))) < 0.50
                ):
                    last_problem = f"model ignored mandatory topic: {topic}"
                    print(last_problem)
                    continue

                duplicate, reason = is_duplicate(
                    app.ROOT, title, topic, script
                )

                if duplicate:
                    last_problem = f"duplicate protection: {reason}"
                    print(last_problem)
                    recent_context = (
                        recent_context
                        + f"\n- [REJECTED THIS RUN] {title} — {topic}"
                    )
                    continue

                keywords_raw = obj.get("visual_keywords", [])
                if isinstance(keywords_raw, list):
                    keywords = [
                        str(x).strip()
                        for x in keywords_raw
                        if str(x).strip()
                    ]
                else:
                    keywords = [
                        x.strip()
                        for x in str(
                            keywords_raw or ""
                        ).split(",")
                        if x.strip()
                    ]

                if not keywords:
                    keywords = [
                        "english learning",
                        "conversation",
                        "speaking practice",
                        "study",
                        "communication",
                    ]

                hook = (
                    str(obj.get("description_hook", "")).strip()
                    or f"Practice natural English with Himel and Niha "
                       f"as they talk about {topic}."
                )

                title_options = obj.get("title_options", [])
                if not isinstance(title_options, list):
                    title_options = []
                title_options = [
                    str(x).strip()[:100]
                    for x in title_options
                    if str(x).strip()
                ][:3] or [title]

                thumbnail_text = str(
                    obj.get("thumbnail_text", "")
                ).strip()
                if not thumbnail_text:
                    thumbnail_text = "SPEAK MORE NATURALLY"

                search_phrases = obj.get("search_phrases", [])
                if not isinstance(search_phrases, list):
                    search_phrases = []
                search_phrases = [
                    str(x).strip()
                    for x in search_phrases
                    if str(x).strip()
                ][:6]

                hashtags = obj.get("hashtags", [])
                if not isinstance(hashtags, list):
                    hashtags = []
                hashtags = [
                    str(x).strip()
                    for x in hashtags
                    if str(x).strip().startswith("#")
                ][:5]

                raw_target_phrases = obj.get("target_phrases", [])
                if not isinstance(raw_target_phrases, list):
                    raw_target_phrases = []
                phrase_candidates = [
                    str(value).strip()
                    for value in raw_target_phrases
                    if str(value).strip()
                ]
                # Recover quoted teaching phrases if the model omits the metadata field.
                for beat in beats:
                    if beat["turn_type"] in {"language_tip", "practice"}:
                        phrase_candidates.extend(
                            re.findall(r'[“"]([^”"]{2,70})[”"]', beat["text"])
                        )
                script_normalized = normalize_text(script)
                target_phrases = []
                for phrase in phrase_candidates:
                    phrase = re.sub(r"\s+", " ", phrase).strip(" .,:;!?")
                    phrase_normalized = normalize_text(phrase)
                    if (
                        phrase
                        and 1 <= len(phrase.split()) <= 7
                        and phrase_normalized
                        and phrase_normalized in script_normalized
                        and phrase_normalized not in {
                            normalize_text(item) for item in target_phrases
                        }
                    ):
                        target_phrases.append(phrase)
                    if len(target_phrases) >= 5:
                        break

                (app.WORK / "learning_phrases.json").write_text(
                    json.dumps(target_phrases, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                (app.WORK / "conversation_beats.json").write_text(
                    json.dumps(
                        beats,
                        indent=2,
                        ensure_ascii=False
                    ),
                    encoding="utf-8",
                )
                (app.WORK / "dialogue_metadata.json").write_text(
                    json.dumps(
                        beats,
                        indent=2,
                        ensure_ascii=False
                    ),
                    encoding="utf-8",
                )
                (app.WORK / "title_options.json").write_text(
                    json.dumps(
                        title_options,
                        indent=2,
                        ensure_ascii=False
                    ),
                    encoding="utf-8",
                )
                (app.WORK / "thumbnail_text.txt").write_text(
                    thumbnail_text[:60],
                    encoding="utf-8",
                )
                (app.WORK / "hashtags.json").write_text(
                    json.dumps(
                        hashtags,
                        indent=2,
                        ensure_ascii=False
                    ),
                    encoding="utf-8",
                )
                (app.WORK / "youtube_metadata.json").write_text(
                    json.dumps(
                        {
                            "title": title[:100],
                            "title_options": title_options,
                            "thumbnail_text": thumbnail_text[:60],
                            "topic": topic[:300],
                            "promise": str(obj.get("promise", "")).strip()[:300],
                            "search_phrases": search_phrases,
                            "hashtags": hashtags,
                            "description_hook": hook[:500],
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )

                print("Script generation and validation completed.")
                print(f"Script length: {word_count} words")
                print(f"Primary title: {title}")
                print(f"Thumbnail text: {thumbnail_text}")

                return (
                    title[:100],
                    topic[:300],
                    keywords[:5],
                    hook[:500],
                    thumbnail_text[:60],
                    script,
                )

    raise RuntimeError(
        "Could not generate a fresh unique episode after 4 attempts. "
        f"Last problem: {last_problem}"
    )


def split_for_kokoro(script, max_chars=420):
    """Split dialogue into short TTS units while retaining conversation beat metadata."""
    chunks = []
    metadata = []
    metadata_path = app.WORK / "conversation_beats.json"
    if metadata_path.exists():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except Exception:
            metadata = []
    meta_cursor = 0

    def split_sentences(text):
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            return []
        sentences = re.split(r"(?<=[.!?])\s+", text)
        out = []
        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue
            if len(sentence) <= max_chars:
                out.append(sentence)
                continue
            pieces = re.split(r"(?<=[,;:])\s+", sentence)
            current = ""
            for piece in pieces:
                if not current:
                    current = piece
                elif len(current) + 1 + len(piece) <= max_chars:
                    current += " " + piece
                else:
                    out.append(current.strip())
                    current = piece
            if current:
                out.append(current.strip())
        return out

    for raw_line in script.splitlines():
        match = re.match(r"^\s*(Himel|Niha):\s*(.+)$", raw_line, flags=re.I)
        if not match:
            continue
        speaker = "Himel" if match.group(1).lower() == "himel" else "Niha"
        source_text = match.group(2).strip()
        turn_type = "reaction"
        delivery = "neutral"
        turn_index = meta_cursor
        if meta_cursor < len(metadata) and metadata[meta_cursor].get("speaker") == speaker:
            turn_type = metadata[meta_cursor].get("turn_type", "reaction")
            delivery = metadata[meta_cursor].get("delivery", "neutral")
            turn_index = metadata[meta_cursor].get("turn_index", meta_cursor)
            meta_cursor += 1
        for sentence in split_sentences(source_text):
            chunks.append((speaker, sentence, turn_index, turn_type, delivery))
    return chunks


def delivery_speed(turn_type, delivery):
    """Keep conversational delivery natural while meeting the 3-minute runtime target."""
    delivery_speeds = {
        "warm": 0.97,
        "curious": 1.00,
        "amused": 1.02,
        "surprised": 1.02,
        "thoughtful": 0.93,
        "reassuring": 0.94,
        "excited": 1.03,
        "emphatic": 0.98,
        "calm": 0.95,
        "playful": 1.02,
        "neutral": 0.98,
    }
    if delivery in delivery_speeds and delivery != "neutral":
        base_speed = delivery_speeds[delivery]
    else:
        base_speed = {
            "hook": 1.01,
            "question": 1.00,
            "story": 0.95,
            "reaction": 1.01,
            "follow_up": 1.00,
            "clarification": 0.96,
            "language_tip": 0.97,
            "practice": 0.94,
            "recap": 0.97,
        }.get(turn_type, 0.98)
    return round(base_speed * 0.92, 2)


def kokoro_segment(speaker, text, index, total, turn_type="reaction", delivery="neutral"):
    voice = KOKORO_HIMEL_VOICE if speaker == "Himel" else KOKORO_NIHA_VOICE
    speed = delivery_speed(turn_type, delivery)
    print(
        f"Kokoro TTS segment {index}/{total} — {speaker} / {voice} "
        f"/ {delivery} / speed={speed:.2f} ({len(text)} chars)..."
    )
    for attempt in range(1, 3):
        try:
            generator = KOKORO_PIPELINE(text, voice=voice, speed=speed)
            audio_parts = [np.asarray(audio, dtype=np.float32) for _, _, audio in generator]
            if not audio_parts:
                raise RuntimeError("Kokoro returned no audio")
            return np.concatenate(audio_parts)
        except Exception as exc:
            print(f"  Kokoro attempt {attempt}/2 failed: {exc}")
            if attempt == 2:
                raise RuntimeError(
                    f"Kokoro TTS failed for {speaker} segment {index}: {exc}"
                ) from exc
    raise RuntimeError("Kokoro TTS failed unexpectedly")


def tts(script):
    from dialogue_qc import is_repeat_invitation

    segments = split_for_kokoro(script)
    print(f"Kokoro TTS: {len(segments)} short conversational segments.")
    audio_parts = []
    timing = []
    practice_pause_windows = []
    cursor = 0.0
    try:
        practice_pause_seconds = float(os.environ.get("PRACTICE_PAUSE_SECONDS", "2.8"))
    except (TypeError, ValueError):
        practice_pause_seconds = 2.8
    practice_pause_seconds = min(4.0, max(1.5, practice_pause_seconds))
    print(f"Repeat-after-us response gap: {practice_pause_seconds:.1f}s after each practice turn.")

    for i, (speaker, text, turn_index, turn_type, delivery) in enumerate(segments, 1):
        audio = kokoro_segment(
            speaker, text, i, len(segments), turn_type=turn_type, delivery=delivery
        )
        seg_seconds = len(audio) / KOKORO_SAMPLE_RATE

        timing.append({
            "speaker": speaker,
            "text": text,
            "start": cursor,
            "end": cursor + seg_seconds,
            "turn_index": turn_index,
            "turn_type": turn_type,
            "delivery": delivery,
        })
        audio_parts.append(audio)
        cursor += seg_seconds

        if i < len(segments):
            next_speaker, next_text, next_turn_index, next_turn_type, next_delivery = segments[i]
            # Natural timing: responses hand off more quickly; a new thought gets
            # a little air, and ellipses are reserved for genuine hesitation.
            if is_repeat_invitation(turn_type, text) and next_turn_index != turn_index:
                # Give the listener real silence only after the invitation, not after the model phrase.
                pause = practice_pause_seconds
                practice_pause_windows.append({
                    "start": round(cursor, 3),
                    "end": round(cursor + pause, 3),
                })
            elif text.endswith("...") or text.endswith("…"):
                pause = 0.34
            elif next_turn_index != turn_index:
                pause = 0.34 if next_speaker != speaker else 0.24
            elif next_speaker != speaker:
                pause = 0.29
            elif text.endswith("?"):
                pause = 0.22
            elif text.endswith("!"):
                pause = 0.20
            else:
                pause = 0.15
            silence = np.zeros(int(KOKORO_SAMPLE_RATE * pause), dtype=np.float32)
            audio_parts.append(silence)
            cursor += pause

    (app.WORK / "tts_segments.json").write_text(
        json.dumps(timing, indent=2),
        encoding="utf-8"
    )
    (app.WORK / "practice_pause_windows.json").write_text(
        json.dumps(practice_pause_windows, indent=2) + "\n",
        encoding="utf-8"
    )

    if not audio_parts:
        raise RuntimeError("Kokoro produced no audio segments")

    # Seven seconds of music-only tail; the locally generated score fades during
    # its final 2.2 seconds for a clean, non-abrupt sign-off.
    outro_silence_seconds = 7.0
    audio_parts.append(
        np.zeros(int(KOKORO_SAMPLE_RATE * outro_silence_seconds), dtype=np.float32)
    )
    cursor += outro_silence_seconds

    audio = np.concatenate(audio_parts)
    wav = app.WORK / "voice.wav"
    sf.write(str(wav), audio, KOKORO_SAMPLE_RATE)
    print(
        f"Combined conversational Kokoro TTS audio: {wav}; "
        f"added {outro_silence_seconds:.1f}s outro music tail."
    )
    return wav



def skip_external_news_for_evergreen_show():
    print("Evergreen English-learning mode: skipping the external news feed.")
    return []


app.REQUIRES_NEWS = False
app.fetch_news = skip_external_news_for_evergreen_show
app.make_episode = make_episode
app.tts = tts

import production_upgrade as visual_upgrade
app.pexels_videos = lambda _keywords: []  # One supplied still image is used throughout; skip B-roll downloads.
app.make_srt = visual_upgrade.make_srt
app.render_video = visual_upgrade.render_video
app.render_shorts = visual_upgrade.render_shorts
app.make_thumbnail = visual_upgrade.make_thumbnail

print("=== ENGLISH-LEARNING STUDIO PRODUCTION ENABLED ===")
print(f"Script model: {OPENAI_TEXT_MODEL}")
print(f"Kokoro Himel: {KOKORO_HIMEL_VOICE}")
print(f"Kokoro Niha: {KOKORO_NIHA_VOICE}")
print("Output: 1920x1080 H.264, supplied opener as full-video background, speaker-positioned captions, no intro sting.")

app.main()
