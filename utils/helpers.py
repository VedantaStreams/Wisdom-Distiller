import os
import re
import math
import subprocess
from utils.claude_client import ask_claude, ClaudeTruncated

# Output ceiling for the long-form calls (full transcript, translation).
# Sonnet 5.5 allows up to 128K; these calls stream, so a high ceiling is safe.
LONG_OUTPUT_TOKENS = 64000


def _split_in_two(text: str) -> tuple:
    """Split text near its middle at the cleanest boundary available."""
    mid = len(text) // 2
    for sep in ("\n\n", ". ", "। ", "\n", " "):
        b = text.rfind(sep, 0, mid)
        if b == -1:
            b = text.find(sep, mid)
        if b > 0:
            cut = b + len(sep)
            return text[:cut], text[cut:]
    return text[:mid], text[mid:]


def _paragraph_chunks(text: str, size: int) -> list:
    """Group paragraphs into chunks of at most `size` chars, never cutting mid-paragraph
    unless a single paragraph is itself longer than `size`."""
    chunks, current = [], ""
    for para in text.split("\n\n"):
        while len(para) > size:
            head, para = _split_in_two(para) if len(para) < 2 * size else (para[:size], para[size:])
            if current:
                chunks.append(current)
                current = ""
            chunks.append(head)
        if current and len(current) + 2 + len(para) > size:
            chunks.append(current)
            current = para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        chunks.append(current)
    return chunks
import tempfile
from pathlib import Path

CHUNK_MB = 24


# ── Register Unicode fonts at module load time ────────────────────────────────
def _register_unicode_fonts():
    """Register Unicode-capable fonts. Called once at module load."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    import os

    candidates = [
        ("UniSerif", "UniSerifBold",
         "/usr/share/fonts/truetype/freefont/FreeSerif.ttf",
         "/usr/share/fonts/truetype/freefont/FreeSerifBold.ttf"),
        ("UniSans", "UniSansBold",
         "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
         "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
        ("UniDejaVu", "UniDejaVuBold",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ]
    for reg_name, bold_name, reg_path, bold_path in candidates:
        if os.path.exists(reg_path):
            try:
                pdfmetrics.registerFont(TTFont(reg_name, reg_path))
                if os.path.exists(bold_path):
                    pdfmetrics.registerFont(TTFont(bold_name, bold_path))
                else:
                    bold_name = reg_name
                return reg_name, bold_name
            except Exception:
                continue
    return "Helvetica", "Helvetica-Bold"

# Register globally when module loads
try:
    _BASE_FONT, _BOLD_FONT = _register_unicode_fonts()
except Exception:
    _BASE_FONT, _BOLD_FONT = "Helvetica", "Helvetica-Bold"


# ── Audio duration ─────────────────────────────────────────────────────────────

def get_duration(path: str) -> float:
    """Get audio duration. Falls back gracefully if ffprobe not available."""
    # Method 1: ffprobe
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30
        )
        val = float(r.stdout.strip())
        if val > 0:
            return val
    except Exception:
        pass

    # Method 2: ffmpeg stderr
    try:
        r = subprocess.run(
            ["ffmpeg", "-i", path],
            capture_output=True, text=True, timeout=30
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr)
        if m:
            h, mn, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return h * 3600 + mn * 60 + s
    except Exception:
        pass

    # Method 3: estimate from file size (128kbps assumption)
    return os.path.getsize(path) / 16000.0


# ── Audio splitting ────────────────────────────────────────────────────────────

def split_audio_ffmpeg(path: str) -> list:
    """Split audio into chunks under 25MB using ffmpeg.
    If file is already small enough, return as-is without calling ffmpeg."""
    file_size_mb = os.path.getsize(path) / (1024 * 1024)

    # Small file — no splitting needed, no ffmpeg call needed
    if file_size_mb <= CHUNK_MB:
        return [path]

    # Large file — need to split using ffmpeg
    duration = get_duration(path)
    n_chunks = math.ceil(file_size_mb / CHUNK_MB)
    chunk_sec = math.ceil(duration / n_chunks)
    tmp_dir = tempfile.mkdtemp()
    chunks = []

    for i in range(n_chunks):
        start = i * chunk_sec
        out = os.path.join(tmp_dir, f"chunk_{i+1}.mp3")
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", path,
             "-ss", str(start), "-t", str(chunk_sec),
             "-acodec", "libmp3lame", "-q:a", "4", out],
            capture_output=True
        )
        if os.path.exists(out) and os.path.getsize(out) > 0:
            chunks.append(out)

    # If splitting failed for any reason, return original file
    if not chunks:
        return [path]

    return chunks


def extract_audio_from_video(video_path: str) -> str:
    """Extract audio from video file using ffmpeg."""
    tmp_dir = tempfile.mkdtemp()
    out = os.path.join(tmp_dir, "extracted_audio.mp3")
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_path,
         "-vn", "-acodec", "libmp3lame", "-q:a", "4", out],
        capture_output=True
    )
    return out


def clean_youtube_url(url: str) -> str:
    """Strip playlist parameters, keep only video ID."""
    import urllib.parse
    parsed = urllib.parse.urlparse(url.strip())
    params = urllib.parse.parse_qs(parsed.query)
    video_id = params.get("v", [None])[0]
    if video_id:
        return f"https://www.youtube.com/watch?v={video_id}"
    return url.strip()


def prepare_audio_chunks(uploaded_files: list) -> list:
    """Save uploaded audio files to disk and split if needed."""
    all_chunks = []
    tmp_dir = tempfile.mkdtemp()
    for i, f in enumerate(uploaded_files):
        suffix = Path(f.name).suffix
        tmp_path = os.path.join(tmp_dir, f"file_{i+1}{suffix}")
        with open(tmp_path, "wb") as out:
            out.write(f.read())
        all_chunks.extend(split_audio_ffmpeg(tmp_path))
    return all_chunks


# ── Transcription ──────────────────────────────────────────────────────────────

def transcribe_chunks(chunks: list, openai_key: str,
                      progress_bar=None, status_text=None,
                      speaker: str = "", scripture: str = "") -> str:
    """Transcribe audio chunks via OpenAI Whisper API.
    Uses prompt hints to improve Sanskrit and spiritual term recognition."""
    from openai import OpenAI
    client = OpenAI(api_key=openai_key)
    parts = []

    # Build a prompt hint to help Whisper recognize spiritual/Sanskrit terms
    base_prompt = (
        "This is a Vedanta spiritual discourse. "
        "Common terms include: Brahman, Atman, Maya, Upanishad, Bhagavad Gita, "
        "Vedanta, Advaita, Guru, Shishya, Sanskrit, shloka, pranam, "
        "Paravidya, Aparavidya, jnana, karma, dharma, moksha, samsara, "
        "Chinmaya Mission, Swami, prana, manas, satyam, annam."
    )
    if speaker:
        base_prompt += f" The speaker is {speaker}."
    if scripture:
        base_prompt += f" The scripture being discussed is {scripture}."

    prev_text = ""
    for i, chunk_path in enumerate(chunks):
        if status_text:
            status_text.markdown(
                f"**Transcribing** part {i+1} of {len(chunks)}..."
            )
        if progress_bar:
            progress_bar.progress(0.05 + (i + 1) / len(chunks) * 0.60)

        # Use last 200 chars of previous chunk as context for continuity
        prompt = base_prompt
        if prev_text:
            prompt += " " + prev_text[-200:]

        with open(chunk_path, "rb") as audio_file:
            response = client.audio.transcriptions.create(
                model="whisper-1",
                file=audio_file,
                response_format="text",
                prompt=prompt
            )
        text = response.strip()
        parts.append(text)
        prev_text = text

        try:
            if any(x in chunk_path for x in ["chunk_", "yt_audio", "extracted"]):
                os.unlink(chunk_path)
        except Exception:
            pass

    return "\n\n".join(parts)


# ── Summarization ──────────────────────────────────────────────────────────────

TRANSLITERATION_NOTE = (
    "CRITICAL RULE — SANSKRIT SCRIPT: Whenever a Sanskrit verse, shloka, or mantra "
    "is referenced or quoted, you MUST display it in the original Devanāgarī script "
    "ONLY (e.g. ॐ, श्रेयान्स्वधर्मो विगुणः परधर्मात्स्वनुष्ठितात्). "
    "Do NOT transliterate Sanskrit verses into English or Roman script. "
    "After the Devanāgarī verse, you may provide the meaning in the output language. "
    "For Sanskrit terms and concepts (not full verses), retain the term and "
    "provide its meaning in parentheses. "
)

STYLE_PROMPTS = {
    "Bullet highlights": (
        TRANSLITERATION_NOTE
        + "Summarize the following discourse as clear bullet points grouped "
        + "under bold thematic headers. Each bullet should be concise."
    ),
    "Main takeaways": (
        TRANSLITERATION_NOTE
        + "List only the top 8-10 main takeaways from this discourse, "
        + "numbered, each in one or two sentences."
    ),
    "Detailed paragraphs": (
        TRANSLITERATION_NOTE
        + "Write a detailed, well-structured summary in prose paragraphs "
        + "covering all major themes, arguments, and conclusions."
    ),
    "Executive brief": (
        TRANSLITERATION_NOTE
        + "Write a crisp executive brief (max 300 words). Lead with the key "
        + "message, then main points and any action items."
    ),
    "Academic digest": (
        TRANSLITERATION_NOTE
        + "Produce an academic-style digest with sections: Overview, "
        + "Key Arguments, Evidence/Examples, Conclusions, and Notable Quotes."
    ),
    "Structured table": (
        "You will produce a structured table summary. "
        "Instructions are handled separately."
    ),
}

TABLE_COLUMNS = {
    "Main Point (verbatim)": "Extract the key point exactly as spoken.",
    "Explanation": "Explain what this point means in your own words.",
    "Example from discourse": "If an example was given, include it. Otherwise write N/A.",
    "Personal Reflection": "Leave this column empty for the reader to fill in.",
}


def summarize_text(transcript: str, style: str,
                   columns: list, anthropic_key: str,
                   custom_prompt: str = "") -> str:
    """Summarize transcript using Claude API."""
    max_chars = 150_000

    focus_note = ""
    if custom_prompt and custom_prompt.strip():
        focus_note = (
            "\n\nSPECIAL FOCUS INSTRUCTIONS — apply these while creating the summary:\n"
            + custom_prompt.strip()
            + "\nReflect these focus areas naturally in the summary content — let them "
            "shape what is included and emphasized. Do NOT insert inline annotation "
            "labels such as [KEY EMPHASIS], [CROSS-REFERENCE], [ANALOGY], or "
            "[SANSKRIT TERM] — produce clean, flowing output only."
        )

    def call_claude(prompt: str, text: str) -> str:
        if len(text) > max_chars:
            parts = [text[i:i+max_chars] for i in range(0, len(text), max_chars)]
            summaries = [
                ask_claude(anthropic_key,
                           f"Summarize this section.{focus_note}\n\n{part}")
                for part in parts
            ]
            combined = "\n\n".join(summaries)
            return ask_claude(anthropic_key, f"{prompt}\n\n{combined}")
        return ask_claude(anthropic_key, f"{prompt}\n\n{text}")

    if style == "Structured table":
        col_desc = "\n".join(
            [f"- {c}: {TABLE_COLUMNS[c]}"
             for c in columns if c in TABLE_COLUMNS]
        )
        prompt = (
            f"Create a markdown table from this discourse with these columns:\n"
            f"{col_desc}\n\n"
            f"Extract 10-15 key points. Format as a proper markdown table "
            f"with | separators. Leave the Personal Reflection column empty. "
            f"CRITICAL: Any Sanskrit verse or shloka MUST appear in Devanāgarī script only "
            f"(never in Roman/English transliteration). After the Devanāgarī, provide meaning. "
            f"For Sanskrit terms, add meaning in parentheses."
            + focus_note
        )
        return call_claude(prompt, transcript)
    else:
        prompt = STYLE_PROMPTS.get(style, STYLE_PROMPTS["Bullet highlights"]) + focus_note
        return call_claude(prompt, transcript)


def structure_transcript(raw: str, anthropic_key: str,
                         speaker: str = "", topic: str = "",
                         scripture: str = "", chapter: str = "",
                         verse_range: str = "",
                         custom_prompt: str = "") -> str:
    """Transform raw transcript into full structured document using Claude SDK."""

    custom_note = ""
    if custom_prompt and custom_prompt.strip():
        custom_note = (
            "\n\n==============================================================\n"
            "SPECIAL FOCUS INSTRUCTIONS — apply throughout the entire transcript:\n"
            "==============================================================\n"
            + custom_prompt.strip()
            + "\n\nHOW TO APPLY THESE INSTRUCTIONS:\n"
            "- Use these instructions to guide HOW you structure and present the content.\n"
            "- Do NOT insert any inline labels or annotations like [KEY EMPHASIS], "
            "[CROSS-REFERENCE], [ANALOGY], or [SANSKRIT TERM] into the text.\n"
            "- Instead, reflect the focus naturally in the structure:\n"
            "  * For stressed points: use bold text (**like this**) or place them "
            "prominently as section headings or opening sentences of paragraphs.\n"
            "  * For cross-references: weave them naturally into the text "
            "(e.g. 'As referenced in the Bhagavatam...' or cite inline).\n"
            "  * For analogies: present them clearly in their own paragraph with "
            "a natural lead-in sentence.\n"
            "  * For Sanskrit terms: include them naturally with meaning in parentheses.\n"
            "  * For quotable statements: present them as standalone paragraph or "
            "blockquote (> text) so they stand out naturally.\n"
            "The output must read as clean, beautiful, flowing prose — "
            "with the focus instructions shaping the content, not labelling it.\n"
        )

    prompt = (
        f"You are an expert Vedantic discourse transcriber.\n"
        f"Speaker: {speaker or 'Not specified'} | Topic: {topic or 'Not specified'} | "
        f"Scripture: {scripture or 'Not specified'} | "
        f"Chapter: {chapter or 'Not specified'} | "
        f"Verses: {verse_range or 'Full discourse'}\n\n"
        "Transform this raw transcript into a complete, beautifully structured document.\n"
        "RULES:\n"
        "1. Include EVERY sentence — do NOT skip or summarize anything.\n"
        "2. Fix grammar and remove filler words only. Preserve all content.\n"
        "3. Organize with ## section headings (Introduction, Main Teaching, "
        "Scriptural Explanation, Story/Analogy, Practical Application, etc.).\n"
        "4. Sanskrit verses MUST appear in Devanagari script only — never Roman.\n"
        "5. End with: ## Concise Summary | ## Key Takeaways | "
        "## Sanskrit Terms Glossary | ## Practical Reflection\n"
        "6. Do NOT use inline annotation labels — write clean flowing prose throughout.\n"
        + custom_note
        + "\nRaw transcript:\n\n"
    )

    def structure_piece(piece: str, final: bool, multipart: bool) -> list:
        """Structure one piece of the transcript. If the reply would be cut off
        (long discourse, many focus presets), split the piece in two and
        structure each half, so no part of the discourse is lost."""
        if not multipart:
            note = ""
        elif final:
            note = "\n[Final part - structure it fully and add all end sections]\n"
        else:
            note = "\n[Partial section - structure it fully; do NOT add the end sections yet]\n"
        try:
            return [ask_claude(anthropic_key, prompt + note + piece,
                               max_tokens=LONG_OUTPUT_TOKENS)]
        except ClaudeTruncated:
            if len(piece) < 4000:
                raise
            first, second = _split_in_two(piece)
            return (structure_piece(first, False, True)
                    + structure_piece(second, final, True))

    CHUNK = 80000
    chunks = []
    pos = 0
    while pos < len(raw):
        end = min(pos + CHUNK, len(raw))
        if end < len(raw):
            b = raw.rfind(". ", pos, end)
            if b != -1:
                end = b + 1
        chunks.append(raw[pos:end])
        pos = end

    parts = []
    for i, chunk in enumerate(chunks):
        parts += structure_piece(chunk, final=(i == len(chunks) - 1),
                                 multipart=len(chunks) > 1)
    return "\n\n---\n\n".join(parts)


# ── Translation ───────────────────────────────────────────────────────────────

LANGUAGES = {
    'English (default)': None,
    'Hindi (हिन्दी)': 'Hindi',
    'Kannada (ಕನ್ನಡ)': 'Kannada',
    'Telugu (తెలుగు)': 'Telugu',
    'Tamil (தமிழ்)': 'Tamil',
    'Marathi (मराठी)': 'Marathi',
    'Gujarati (ગુજરાતી)': 'Gujarati',
}

def translate_text(text, language, anthropic_key):
    """Translate text fully into target language. Sanskrit terms preserved as-is."""
    # Indian scripts take several times more tokens than English, so translate
    # in modest chunks split at paragraph boundaries.
    max_chars = 30_000

    instruction = (
        "You are a translator. Translate ALL of the following text completely into "
        + language + ". "
        "Every word, label, heading, bullet point, and sentence must be in "
        + language + " only. "
        "Do NOT leave any English words in the output except for: "
        "proper nouns (names of people and places), "
        "and technical terms that have no equivalent in " + language + ". "
        "CRITICAL — SANSKRIT SCRIPT: Any Sanskrit verse, shloka, or mantra "
        "MUST remain in Devanāgarī script (e.g. नमस्ते, ॐ तत् सत्). "
        "Do NOT transliterate Sanskrit verses into Roman script or " + language + " script. "
        "Sanskrit concepts (Ātman, Brahman, Maya etc.) may be kept as-is or transliterated "
        "into the target language script — but full verses stay in Devanāgarī only. "
        "Preserve the structure, formatting, bullet points, and headings exactly. "
        "The entire output must read as natural, fluent " + language + "."
    )

    def call(t):
        try:
            return ask_claude(anthropic_key, instruction + "\n\n" + t,
                              max_tokens=LONG_OUTPUT_TOKENS)
        except ClaudeTruncated:
            if len(t) < 4000:
                raise
            first, second = _split_in_two(t)
            return call(first) + "\n\n" + call(second)

    return "\n\n".join(call(p) for p in _paragraph_chunks(text, max_chars))



# ── Discourse Insights ────────────────────────────────────────────────────────

def analyze_discourse(
    transcript: str,
    anthropic_key: str,
    speaker_hint: str = "",
    topic_hint: str = "",
    scripture_hint: str = ""
) -> dict:
    """Analyze transcript for speaker, topic, scriptures, key terms.
    Optional hints provided by the user take priority over auto-detection."""
    import json

    # Build context from user hints
    hints = ""
    if speaker_hint:
        hints += f"The speaker is: {speaker_hint}.\n"
    if topic_hint:
        hints += f"The topic/text is: {topic_hint}.\n"
    if scripture_hint:
        hints += f"The scripture being discussed is: {scripture_hint}.\n"
    if hints:
        hints = "Context provided by user:\n" + hints + "\n"

    prompt = (
        "Analyze the following spiritual discourse transcript and extract structured insights. "
        + hints +
        "Use the user-provided context above as authoritative — do not contradict it. "
        "For anything not provided, infer from the transcript. "
        "Respond ONLY in this exact JSON format with no extra text:\n"
        "{\n"
        '  "speaker": "Name of speaker",\n'
        '  "topic": "Main topic or theme in one sentence",\n'
        '  "scripture_text": "Primary scripture being discussed",\n'
        '  "scriptures": ["Specific verses referenced e.g. Bhagavad Gita 2.20"],\n'
        '  "key_terms": ["Key Sanskrit terms used"],\n'
        '  "tradition": "e.g. Advaita Vedanta / Chinmaya Mission / etc."\n'
        "}\n\n"
        "Transcript:\n" + transcript[:8000]
    )

    try:
        text = ask_claude(anthropic_key, prompt).strip()
        text = text.replace("```json", "").replace("```", "").strip()
        return json.loads(text)
    except Exception:
        return {
            "speaker": speaker_hint or "Unknown",
            "topic": topic_hint or "Could not determine",
            "scripture_text": scripture_hint or "Unknown",
            "scriptures": [],
            "key_terms": [],
            "tradition": "Unknown"
        }


# ── PDF export ─────────────────────────────────────────────────────────────────

def _parse_table_lines(table_lines: list):
    """Parse markdown table rows ("| a | b |") into (headers, rows), or None."""
    if len(table_lines) < 2:
        return None
    def is_sep(row):
        return all(set(c.replace("-","").replace(":","").strip()) <= {""} for c in row)
    rows = []
    for line in table_lines:
        cells = [c.strip() for c in line.split("|")[1:-1]]
        if not is_sep(cells):
            rows.append(cells)
    if len(rows) < 2:
        return None
    return rows[0], rows[1:]


def _parse_markdown_table(content: str):
    """Return (headers, rows) when the content IS a table (table rows make up
    most of its lines); None for prose, even prose that contains a table.
    A transcript with a glossary table must not be exported as just the table."""
    lines = [l.strip() for l in content.strip().split("\n") if l.strip()]
    table_lines = [l for l in lines if l.startswith("|")]
    if not lines or len(table_lines) < 0.8 * len(lines):
        return None
    return _parse_table_lines(table_lines)


def _md_blocks(content: str) -> list:
    """Split prose into ("line", text) entries, with each run of markdown table
    rows collapsed into one ("table", headers, rows) entry, in document order."""
    blocks, pending = [], []

    def flush():
        if pending:
            parsed = _parse_table_lines(pending)
            if parsed:
                blocks.append(("table", parsed[0], parsed[1]))
            else:
                blocks.extend(("line", l) for l in pending)
            pending.clear()

    for line in content.split("\n"):
        s = line.strip()
        if s.startswith("|"):
            pending.append(s)
            continue
        flush()
        blocks.append(("line", s))
    flush()
    return blocks


def _html_table(headers: list, rows: list, fmt=lambda t: t) -> str:
    """Markdown table rows as a styled HTML table (WeasyPrint PDF)."""
    header_cells = "".join(f"<th>{fmt(h)}</th>" for h in headers)
    body_rows = ""
    for i, row in enumerate(rows):
        row = row + [""] * (len(headers) - len(row))
        bg = "#f9f6f0" if i % 2 == 0 else "#ffffff"
        cells = "".join(f"<td>{fmt(c)}</td>" for c in row)
        body_rows += f'<tr style="background:{bg};">{cells}</tr>'
    return (f"<table><thead><tr>{header_cells}</tr></thead>"
            f"<tbody>{body_rows}</tbody></table>")


def make_pdf(title: str, content: str,
             speaker: str = "", topic: str = "",
             scripture: str = "", language: str = "",
             verses: list = None, key_terms: list = None) -> bytes:
    """Generate a PDF. Includes discourse header if details provided."""
    verses = verses or []
    key_terms = key_terms or []
    try:
        import weasyprint  # noqa
        return _make_pdf_weasyprint(title, content,
                                    speaker=speaker, topic=topic,
                                    scripture=scripture, language=language,
                                    verses=verses, key_terms=key_terms)
    except ImportError:
        return _make_pdf_reportlab(title, content,
                                   speaker=speaker, topic=topic,
                                   scripture=scripture, language=language,
                                   verses=verses, key_terms=key_terms)
    except Exception:
        return _make_pdf_reportlab(title, content,
                                   speaker=speaker, topic=topic,
                                   scripture=scripture, language=language,
                                   verses=verses, key_terms=key_terms)


def _weasyprint_write_pdf(html_string):
    """Write PDF with Telugu font subsetting bug workaround."""
    from weasyprint import HTML
    import fontTools.ttLib.tables.O_S_2f_2 as os2_module

    def safe_set_unicode_ranges(self, bits):
        bits = {b for b in bits if 0 <= b <= 122}
        original_set(self, bits)

    original_set = os2_module.table_O_S_2f_2.setUnicodeRanges
    os2_module.table_O_S_2f_2.setUnicodeRanges = safe_set_unicode_ranges
    try:
        return HTML(string=html_string).write_pdf()
    finally:
        os2_module.table_O_S_2f_2.setUnicodeRanges = original_set


def _make_pdf_weasyprint(title: str, content: str,
                         speaker: str = "", topic: str = "",
                         scripture: str = "", language: str = "",
                         verses: list = None, key_terms: list = None) -> bytes:
    """PDF via weasyprint — supports all Indian scripts natively."""
    from weasyprint import HTML
    verses = verses or []
    key_terms = key_terms or []

    parsed = _parse_markdown_table(content)
    is_table = parsed is not None

    if is_table:
        headers, rows = parsed
        main_content = _html_table(headers, rows)
        landscape = "size: A4 landscape;"
    else:
        import re as _re
        def _md_inline(t):
            t = _re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', t)
            t = _re.sub(r'__(.+?)__', r'<strong>\1</strong>', t)
            t = _re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<em>\1</em>', t)
            return t
        paragraphs = ""
        in_list = False
        for block in _md_blocks(content):
            if block[0] == "table":
                if in_list: paragraphs += "</ul>"; in_list = False
                paragraphs += _html_table(block[1], block[2], _md_inline)
                continue
            s = block[1]
            if s.startswith("### "):
                if in_list: paragraphs += "</ul>"; in_list = False
                paragraphs += f"<h3>{_md_inline(s[4:])}</h3>"
            elif s.startswith("## "):
                if in_list: paragraphs += "</ul>"; in_list = False
                paragraphs += f"<h2>{_md_inline(s[3:])}</h2>"
            elif s.startswith("# "):
                if in_list: paragraphs += "</ul>"; in_list = False
                paragraphs += f"<h1>{_md_inline(s[2:])}</h1>"
            elif s.startswith("> "):
                if in_list: paragraphs += "</ul>"; in_list = False
                paragraphs += f"<blockquote>{_md_inline(s[2:])}</blockquote>"
            elif s.startswith("- ") or s.startswith("* ") or s.startswith("• "):
                if not in_list: paragraphs += "<ul>"; in_list = True
                item = s[2:] if s[0] in "-*•" else s[2:]
                paragraphs += f"<li>{_md_inline(item)}</li>"
            elif s == "":
                if in_list: paragraphs += "</ul>"; in_list = False
            else:
                if in_list: paragraphs += "</ul>"; in_list = False
                paragraphs += f"<p>{_md_inline(s)}</p>"
        if in_list:
            paragraphs += "</ul>"
        main_content = paragraphs
        landscape = "size: A4 portrait;"

    import os as _os
    _noto_devanagari = '/usr/share/fonts/truetype/noto/NotoSerifDevanagari-Regular.ttf'
    _noto_kannada = '/usr/share/fonts/truetype/noto/NotoSansKannada-Regular.ttf'
    _noto_telugu = '/usr/share/fonts/truetype/noto/NotoSansTelugu-Regular.ttf'
    _noto_tamil = '/usr/share/fonts/truetype/noto/NotoSansTamil-Regular.ttf'
    _noto_gujarati = '/usr/share/fonts/truetype/noto/NotoSansGujarati-Regular.ttf'

    _font_faces = ""
    for _fname, _fpath in [
        ("NotoSerif", _noto_devanagari),
        ("NotoKannada", _noto_kannada),
        ("NotoTelugu", _noto_telugu),
        ("NotoTamil", _noto_tamil),
        ("NotoGujarati", _noto_gujarati),
    ]:
        if _os.path.exists(_fpath):
            _font_faces += f"@font-face {{ font-family: '{_fname}'; src: url('{_fpath}'); }}"

    # Build discourse header block for PDF
    header_html = ""
    if any([speaker, topic, scripture, verses, key_terms]):
        def _cell(label, value, color="#1a1a1a"):
            return (
                f"<div style='flex:1;padding:0.6rem 1rem;'>"
                f"<div style='font-size:7pt;color:#888;text-transform:uppercase;"
                f"letter-spacing:0.8px;margin-bottom:3px;'>{label}</div>"
                f"<div style='font-size:8pt;font-weight:700;color:{color};'>"
                f"{value or chr(8212)}</div></div>"
            )
        verse_str = " · ".join(verses) if verses else "—"
        terms_str = " · ".join(key_terms) if key_terms else "—"
        header_html = (
            "<div style='border-top:4px solid #c9a96e;border-radius:8px;"
            "background:#f9f6f0;margin-bottom:16px;'>"
            "<div style='font-size:7pt;color:#c9a96e;text-transform:uppercase;"
            "letter-spacing:1px;font-weight:600;padding:8px 16px 4px;'>"
            "✦ Discourse Details</div>"
            "<div style='display:flex;border-top:1px solid #e8ddd0;'>"
            + _cell("🎙️ Speaker", speaker)
            + _cell("📖 Topic", topic)
            + _cell("📚 Scripture", scripture, "#8B6914")
            + _cell("🌐 Language", language or "English (default)")
            + "</div>"
            + (
                "<div style='border-top:1px solid #e8ddd0;padding:6px 16px;'>"
                f"<span style='font-size:7pt;color:#888;text-transform:uppercase;"
                f"letter-spacing:0.8px;'>📜 Verses Referenced</span>&nbsp;"
                f"<span style='font-size:9pt;color:#8B6914;'>{verse_str}</span>"
                f"<br/>"
                f"<span style='font-size:7pt;color:#888;text-transform:uppercase;"
                f"letter-spacing:0.8px;'>🔑 Key Terms</span>&nbsp;"
                f"<span style='font-size:9pt;color:#555;font-style:italic;'>{terms_str}</span>"
                "</div>"
                if (verses or key_terms) else ""
            )
            + "</div></div>"
        )

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<style>
{_font_faces}
@page {{ {landscape} margin: 1.5cm; }}
body {{
    font-family: 'NotoSerif', 'NotoKannada', 'NotoTelugu', 'NotoTamil',
                 'NotoGujarati', FreeSerif, FreeSans, serif;
    font-size: 10px;
    color: #111;
    line-height: 1.6;
}}
h1 {{ font-size: 18px; color: #c9a96e; text-align: center; margin-bottom: 16px; }}
h2 {{ font-size: 14px; color: #333; margin-top: 12px; }}
p {{ margin: 4px 0 8px; }}
li {{ margin: 3px 0; }}
table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 9px;
    margin: 8px 0 12px;
    page-break-inside: auto;
}}
thead tr {{
    background: #c9a96e;
    color: white;
}}
th {{
    padding: 5px 8px;
    text-align: left;
    font-weight: 600;
    font-size: 7px;
    border: 1px solid #b8935a;
}}
td {{
    padding: 6px 8px;
    border: 1px solid #ddd;
    vertical-align: top;
    line-height: 1.5;
}}
tr {{ page-break-inside: avoid; }}
</style>
</head>
<body>
<h1>{title}</h1>
{header_html}
{main_content}
</body>
</html>"""

    return _weasyprint_write_pdf(html)


def _make_pdf_reportlab(title: str, content: str,
                        speaker: str = "", topic: str = "",
                        scripture: str = "", language: str = "",
                        verses: list = None, key_terms: list = None) -> bytes:
    """Fallback PDF via reportlab with FreeSerif font."""
    verses = verses or []
    key_terms = key_terms or []
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.lib import colors
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                     Table, TableStyle)
    from reportlab.lib.enums import TA_CENTER
    import io

    base_font, bold_font = _BASE_FONT, _BOLD_FONT
    parsed = _parse_markdown_table(content)
    is_table = parsed is not None
    pagesize = landscape(A4) if is_table else A4
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=pagesize,
                            leftMargin=1.5*cm, rightMargin=1.5*cm,
                            topMargin=2*cm, bottomMargin=2*cm)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("T", parent=styles["Title"], fontName=bold_font,
                                  fontSize=16, textColor=colors.HexColor("#c9a96e"),
                                  spaceAfter=12, alignment=TA_CENTER)
    body_style = ParagraphStyle("B", parent=styles["Normal"], fontName=base_font,
                                 fontSize=10, leading=16, spaceAfter=8,
                                 textColor=colors.HexColor("#222222"))
    cell_style = ParagraphStyle("C", parent=styles["Normal"], fontName=base_font,
                                 fontSize=8.5, leading=13, wordWrap="CJK")
    header_style = ParagraphStyle("H", parent=styles["Normal"], fontName=bold_font,
                                   fontSize=9, leading=12,
                                   textColor=colors.white, alignment=TA_CENTER)
    story = [Paragraph(title, title_style), Spacer(1, 0.4*cm)]

    # Add discourse header if details provided
    if any([speaker, topic, scripture, verses, key_terms]):
        from reportlab.platypus import Table, TableStyle
        from reportlab.lib import colors as rl_colors
        verse_str = " · ".join(verses) if verses else "—"
        terms_str = " · ".join(key_terms) if key_terms else "—"
        page_w = (landscape(A4)[0] if is_table else A4[0]) - 3*cm
        hdr_data = [[
            Paragraph(f"<b>🎙️ Speaker</b><br/>{speaker or '—'}", body_style),
            Paragraph(f"<b>📖 Topic</b><br/>{topic or '—'}", body_style),
            Paragraph(f"<b>📚 Scripture</b><br/>{scripture or '—'}", body_style),
            Paragraph(f"<b>🌐 Language</b><br/>{language or 'English'}", body_style),
        ]]
        htbl = Table(hdr_data, colWidths=[page_w/4]*4)
        htbl.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,-1), rl_colors.HexColor("#f9f6f0")),
            ("LINEABOVE",  (0,0), (-1,0),  3, rl_colors.HexColor("#c9a96e")),
            ("GRID",       (0,0), (-1,-1), 0.5, rl_colors.HexColor("#e8ddd0")),
            ("TOPPADDING",    (0,0), (-1,-1), 8),
            ("BOTTOMPADDING", (0,0), (-1,-1), 8),
            ("LEFTPADDING",   (0,0), (-1,-1), 10),
        ]))
        story.append(htbl)
        if verses or key_terms:
            vtbl = Table([[
                Paragraph(f"<b>📜 Verses Referenced:</b> {verse_str}", body_style),
                Paragraph(f"<b>🔑 Key Terms:</b> <i>{terms_str}</i>", body_style),
            ]], colWidths=[page_w/2, page_w/2])
            vtbl.setStyle(TableStyle([
                ("BACKGROUND", (0,0), (-1,-1), rl_colors.HexColor("#f9f6f0")),
                ("GRID",       (0,0), (-1,-1), 0.5, rl_colors.HexColor("#e8ddd0")),
                ("TOPPADDING",    (0,0), (-1,-1), 6),
                ("BOTTOMPADDING", (0,0), (-1,-1), 6),
                ("LEFTPADDING",   (0,0), (-1,-1), 10),
            ]))
            story.append(vtbl)
        story.append(Spacer(1, 0.4*cm))

    def _rl_table(headers, rows, page_w, fmt=lambda t: t, bottom_pad=20):
        table_data = [[Paragraph(fmt(h), header_style) for h in headers]]
        for row in rows:
            row = row + [""] * (len(headers) - len(row))
            table_data.append([Paragraph(fmt(c), cell_style) for c in row])
        col_w = page_w / len(headers)
        tbl = Table(table_data, colWidths=[col_w]*len(headers), repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#c9a96e")),
            ("TEXTCOLOR",  (0,0), (-1,0), colors.white),
            ("VALIGN",     (0,0), (-1,-1), "TOP"),
            ("ROWBACKGROUNDS", (0,1), (-1,-1),
             [colors.HexColor("#f9f6f0"), colors.HexColor("#ffffff")]),
            ("GRID", (0,0), (-1,-1), 0.5, colors.HexColor("#cccccc")),
            ("TOPPADDING",    (0,0), (-1,-1), 6),
            ("BOTTOMPADDING", (0,0), (-1,-1), bottom_pad),
            ("LEFTPADDING",   (0,0), (-1,-1), 6),
            ("RIGHTPADDING",  (0,0), (-1,-1), 6),
        ]))
        return tbl

    if is_table:
        headers, rows = parsed
        story.append(_rl_table(headers, rows, landscape(A4)[0] - 3*cm))
    else:
        import re as _re2
        def _rl_inline(t):
            # escape XML special chars first
            t = t.replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")
            # bold
            t = _re2.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', t)
            t = _re2.sub(r'__(.+?)__', r'<b>\1</b>', t)
            # italic
            t = _re2.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<i>\1</i>', t)
            return t
        in_list = False
        for block in _md_blocks(content):
            if block[0] == "table":
                story.append(_rl_table(block[1], block[2], A4[0] - 3*cm,
                                       _rl_inline, bottom_pad=6))
                story.append(Spacer(1, 0.3*cm))
                continue
            s = block[1]
            if s.startswith("### "):
                story.append(Spacer(1, 0.15*cm))
                story.append(Paragraph(_rl_inline(s[4:]), header_style))
            elif s.startswith("## "):
                story.append(Spacer(1, 0.2*cm))
                story.append(Paragraph(_rl_inline(s[3:]), header_style))
            elif s.startswith("# "):
                story.append(Spacer(1, 0.2*cm))
                story.append(Paragraph(_rl_inline(s[2:]), header_style))
            elif s.startswith("> "):
                story.append(Paragraph(_rl_inline(s[2:]), body_style))
            elif s.startswith("- ") or s.startswith("* ") or s.startswith("• "):
                item = s[2:] if s[0] in "-*•" else s[2:]
                story.append(Paragraph("• " + _rl_inline(item), body_style))
            elif s == "":
                story.append(Spacer(1, 0.15*cm))
            else:
                story.append(Paragraph(_rl_inline(s), body_style))
    doc.build(story)
    return buffer.getvalue()


def make_docx(title: str, content: str, speaker: str = "", topic: str = "",
              scripture: str = "", language: str = "", **kwargs) -> bytes:
    """Generate a DOCX from text content. Renders markdown tables as real Word tables."""
    from docx import Document
    from docx.shared import Pt, RGBColor, Cm
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    import io

    doc = Document()

    # Set landscape for tables
    parsed = _parse_markdown_table(content)
    is_table = parsed is not None

    if is_table:
        section = doc.sections[0]
        section.orientation = 1  # landscape
        section.page_width, section.page_height = section.page_height, section.page_width

    heading = doc.add_heading(title, level=0)
    heading.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for run in heading.runs:
        run.font.color.rgb = RGBColor(0xC9, 0xA9, 0x6E)
        run.font.size = Pt(18)
        run.font.name = "Arial Unicode MS"  # Unicode font for heading

    doc.add_paragraph()

    def _docx_table(headers, rows, col_width, fmt=lambda t: t):
        # Add Word table
        num_cols = len(headers)
        tbl = doc.add_table(rows=1 + len(rows), cols=num_cols)
        tbl.style = "Table Grid"

        # Header row
        hdr_cells = tbl.rows[0].cells
        for i, h in enumerate(headers):
            hdr_cells[i].text = fmt(h)
            for run in hdr_cells[i].paragraphs[0].runs:
                run.bold = True
                run.font.size = Pt(9)
                run.font.name = "Arial Unicode MS"
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            # Gold background for header
            tc = hdr_cells[i]._tc
            tcPr = tc.get_or_add_tcPr()
            shd = OxmlElement("w:shd")
            shd.set(qn("w:val"), "clear")
            shd.set(qn("w:color"), "auto")
            shd.set(qn("w:fill"), "C9A96E")
            tcPr.append(shd)

        # Data rows
        for r_idx, row in enumerate(rows):
            row = row + [""] * (num_cols - len(row))
            row_cells = tbl.rows[r_idx + 1].cells
            # Alternating row background
            fill_color = "F9F6F0" if r_idx % 2 == 0 else "FFFFFF"
            for c_idx, cell_text in enumerate(row[:num_cols]):
                row_cells[c_idx].text = fmt(cell_text)
                run = row_cells[c_idx].paragraphs[0].runs
                if run:
                    run[0].font.size = Pt(8)
                    run[0].font.name = "Arial Unicode MS"  # Supports Sanskrit
                # Row background
                tc = row_cells[c_idx]._tc
                tcPr = tc.get_or_add_tcPr()
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:color"), "auto")
                shd.set(qn("w:fill"), fill_color)
                tcPr.append(shd)

        # Fixed column widths
        for col in tbl.columns:
            for cell in col.cells:
                cell.width = col_width

    if is_table:
        headers, rows = parsed
        _docx_table(headers, rows, Cm(5))

    else:
        import re as _re3
        def _clean(t):
            # strip ** and * markers, return plain text for docx
            t = _re3.sub(r'\*\*(.+?)\*\*', r'\1', t)
            t = _re3.sub(r'__(.+?)__', r'\1', t)
            t = _re3.sub(r'\*(.+?)\*', r'\1', t)
            return t
        def _add_bold_run(para, t):
            # split on **...** and add bold/normal runs
            parts = _re3.split(r'(\*\*[^*]+\*\*)', t)
            for part in parts:
                if part.startswith('**') and part.endswith('**'):
                    run = para.add_run(part[2:-2])
                    run.bold = True
                    run.font.name = "Arial Unicode MS"
                else:
                    run = para.add_run(_re3.sub(r'\*(.+?)\*', r'\1', part))
                    run.font.name = "Arial Unicode MS"
        sec = doc.sections[0]
        usable_w = sec.page_width - sec.left_margin - sec.right_margin
        for block in _md_blocks(content):
            if block[0] == "table":
                _docx_table(block[1], block[2],
                            int(usable_w / len(block[1])), _clean)
                doc.add_paragraph()
                continue
            s = block[1]
            if s.startswith("### "):
                h = doc.add_heading(_clean(s[4:]), level=3)
                h.runs[0].font.name = "Arial Unicode MS"
            elif s.startswith("## "):
                h = doc.add_heading(_clean(s[3:]), level=2)
                h.runs[0].font.name = "Arial Unicode MS"
            elif s.startswith("# "):
                h = doc.add_heading(_clean(s[2:]), level=1)
                h.runs[0].font.name = "Arial Unicode MS"
            elif s.startswith("> "):
                p = doc.add_paragraph()
                _add_bold_run(p, s[2:])
            elif s.startswith("- ") or s.startswith("* ") or s.startswith("• "):
                item = s[2:] if s[0] in "-*•" else s[2:]
                p = doc.add_paragraph(style="List Bullet")
                _add_bold_run(p, item)
            elif s:
                p = doc.add_paragraph()
                _add_bold_run(p, s)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ── Markdown table to HTML ─────────────────────────────────────────────────────

def markdown_table_to_html(md: str) -> str:
    """Convert a markdown table into a styled Excel-like HTML table."""
    lines = [l.strip() for l in md.strip().split("\n") if l.strip()]
    table_lines = [l for l in lines if l.startswith("|")]

    if not table_lines:
        return "<div class=\"output-box\">" + md + "</div>"

    rows = []
    for line in table_lines:
        cells = [c.strip() for c in line.split("|")[1:-1]]
        rows.append(cells)

    # Remove separator rows like |---|---|
    def is_separator(row):
        return all(set(c.replace("-", "").replace(":", "").strip()) <= {""} for c in row)

    rows = [r for r in rows if not is_separator(r)]

    if not rows:
        return "<div class=\"output-box\">" + md + "</div>"

    header = rows[0]
    body = rows[1:]

    th_cells = "".join(f"<th>{h}</th>" for h in header)
    tbody_rows = ""
    for i, row in enumerate(body):
        while len(row) < len(header):
            row.append("")
        bg = "#161616" if i % 2 == 0 else "#1a1a1a"
        td_cells = "".join(f"<td>{c}</td>" for c in row)
        tbody_rows += f"<tr style=\"background:{bg};\">{td_cells}</tr>"

    return (
        "<div style=\"overflow-x:auto; margin-top:1rem;\">"
        "<table style=\"width:100%; border-collapse:collapse; font-size:0.85rem;"
        " font-family:'DM Sans',sans-serif; color:#d4c9b8;"
        " border:1px solid #2a2a2a; border-radius:8px; overflow:hidden;\">"
        "<thead>"
        "<tr style=\"background:#1e1a14; border-bottom:2px solid #c9a96e;\">"
        + th_cells
        + "</tr></thead><tbody>"
        + tbody_rows
        + "</tbody></table></div>"
    )


TABLE_CSS = (
    "<style>"
    "table th { padding: 8px 14px; text-align: left; color: #c9a96e;"
    " font-weight: 500; font-size: 0.72rem; letter-spacing: 0.4px;"
    " text-transform: uppercase; border-right: 1px solid #2a2a2a; }"
    "table td { padding: 9px 14px; border-right: 1px solid #1e1e1e;"
    " border-bottom: 1px solid #1e1e1e; vertical-align: top; line-height: 1.6; }"
    "table tr:hover td { background: #222 !important; }"
    "table td:last-child, table th:last-child { border-right: none; }"
    "</style>"
)
