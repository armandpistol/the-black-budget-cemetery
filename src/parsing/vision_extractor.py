# noinspection HttpUrlsUsage,PyUnresolvedReferences,PyPackageRequirements
"""
vision_extractor.py
Tri-Modal in-memory intelligence extraction engine:
- Documents & Microfilm (.pdf, .jpg, .png) -> 2-Page Interior Forensic Stitcher -> Qwen 2.5-VL (7B)
- Archival Motion Video (.mp4, .mov)       -> OpenCV 3-Keyframe RAM Slicer -> Qwen 2.5-VL (7B)
- Declassified Audio Tapes (.mp3, .wav)    -> LiteLLM Whisper Transcription -> Qwen 2.5 (7B)
Enforces the BlackBudgetCemeterySchema Pydantic v2 contract with zero temporary disk bloat.
"""

import base64
import io
import os
import pathlib
import re
import sys
import tempfile
from typing import Any, Dict, List

import cv2
import numpy as np
import requests
from litellm import completion, transcription
from pdf2image import convert_from_bytes, convert_from_path
from PIL import Image
from pydantic import ValidationError

# Anchor project root into sys.path so 'from src.models...' resolves in both CLI and Airflow
PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models.schemas import BlackBudgetCemeterySchema

IMAGE_DOC_EXTENSIONS = (".pdf", ".jpg", ".jpeg", ".png")
VIDEO_EXTENSIONS = (".mp4", ".mov", ".avi")
AUDIO_EXTENSIONS = (".mp3", ".wav", ".m4a")


def pil_image_to_base64(image: Image.Image, max_dim: int = 800) -> str:
    """
    Downscales a PIL Image in RAM to max_dim and serializes to Base64 JPEG.
    Why: Keeps vision token count compact for 6GB VRAM while preserving fine typewriter legibility.
    """
    rgb_image = image.convert("RGB")
    rgb_image.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    rgb_image.save(buffer, format="JPEG", quality=88)
    return base64.b64encode(buffer.getvalue()).decode("utf-8")


def extract_video_keyframes_to_ram(video_path: str, num_frames: int = 3) -> List[Image.Image]:
    """
    Samples `num_frames` evenly-spaced keyframes from an archival .mp4/.mov video into PIL Images.
    Why: Allows Qwen 2.5-VL to analyze gun-camera or radar-scope footage without frame-by-frame VRAM overload.
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise ValueError(f"Failed to open video stream: {video_path}")

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    step = max(1, total_frames // (num_frames + 1))
    keyframes: List[Image.Image] = []

    try:
        for i in range(1, num_frames + 1):
            target_idx = min(i * step, total_frames - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, target_idx)
            success, frame_bgr = cap.read()
            if success and frame_bgr is not None:
                frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
                keyframes.append(Image.fromarray(np.asarray(frame_rgb)))
    finally:
        cap.release()

    if not keyframes:
        raise ValueError(f"No readable video frames extracted from: {video_path}")
    return keyframes


def _score_page_information_density(img: Image.Image) -> float:
    """
    Computes an optical 'narrative density' score for a rendered PDF page in RAM using
    Pillow's C-accelerated 256-bin grayscale histogram.
    Why: Declassified cover sheets, routing slips, and administrative forms have either sparse
    ink (<4%) or solid black redaction blocks (>60%). Dense typewritten narrative pages score highest.
    """
    hist = img.convert("L").histogram()
    total_pixels = float(sum(hist)) or 1.0
    # Pixels with brightness 0..184 represent dark ink on light archival paper (185..255)
    dark_ink_pixels = float(sum(hist[:185]))
    ink_ratio = dark_ink_pixels / total_pixels
    if ink_ratio < 0.04 or ink_ratio > 0.60:
        return ink_ratio * 0.1
    return ink_ratio


def _stitch_pages_vertically(pages: List[Image.Image]) -> Image.Image:
    """
    Stitches up to 2 high-density PDF pages vertically in RAM into a single composite image.
    Why: Doubles the narrative intelligence extracted per document while keeping Qwen 2.5-VL
    to a single image payload so a 6GB GTX 1660 Ti never runs out of VRAM.
    """
    if len(pages) == 1:
        return pages[0]

    target_width = max(p.width for p in pages)
    resized: List[Image.Image] = []
    total_height = 0
    for p in pages:
        rgb = p.convert("RGB")
        if rgb.width != target_width:
            scale = target_width / float(rgb.width)
            rgb = rgb.resize((target_width, int(rgb.height * scale)), Image.Resampling.LANCZOS)
        resized.append(rgb)
        total_height += rgb.height

    canvas = Image.new("RGB", (target_width, total_height), color=(255, 255, 255))
    y_offset = 0
    for r_img in resized:
        canvas.paste(r_img, (0, y_offset))
        y_offset += r_img.height
    return canvas


def select_forensic_pdf_pages(pages: List[Image.Image], target_count: int = 1) -> List[Image.Image]:
    """
    Given candidate PDF pages (1..10), bypasses Page 1 bureaucratic cover/form sheets on
    multi-page PDFs, selects the top 2 densest interior narrative pages, and vertically
    stitches them into 1 VRAM-safe composite frame.
    """
    if len(pages) <= 1:
        return pages

    scored = []
    for idx, p in enumerate(pages):
        base_score = _score_page_information_density(p)
        # On PDFs with 3+ pages, Page 1 (idx 0) is almost always a cover sheet or AF Form routing slip
        if len(pages) >= 3 and idx == 0:
            priority_weight = 0.25
        elif idx >= 1:
            priority_weight = 1.35
        else:
            priority_weight = 1.0
        scored.append((base_score * priority_weight, idx, p))

    scored.sort(key=lambda item: item[0], reverse=True)
    # Grab the top 2 narrative pages and sort them back into natural reading order
    num_to_stitch = min(2, len(pages))
    top_picks = sorted(scored[:num_to_stitch], key=lambda item: item[1])
    chosen_imgs = [item[2] for item in top_picks]
    chosen_page_nums = [item[1] + 1 for item in top_picks]

    print(
        f"  [Forensic Page Sniper] Scanned {len(pages)} PDF pages -> "
        f"Stitched top interior narrative Page(s) {chosen_page_nums} (bypassed cover/admin sheet)."
    )
    stitched_canvas = _stitch_pages_vertically(chosen_imgs)
    return [stitched_canvas][:max(1, target_count)]


def load_visual_pages_into_ram(source: str, dpi: int = 150, max_pages: int = 1) -> List[Image.Image]:
    """
    Amphibious visual loader: accepts local or HTTP (.pdf, .jpg, .png, .mp4, .mov)
    and returns a list of PIL.Image objects in memory.
    For PDFs, scans up to the first 10 pages to bypass cover sheets and administrative forms,
    stitching the 2 best interior narrative pages into 1 VRAM-safe image.
    """
    lower_src = source.lower()
    scan_window = max(max_pages, 10)

    # Branch 1: Remote HTTP/HTTPS URL streaming
    if source.startswith(("http://", "https://")):
        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
        resp = requests.get(source, headers=headers, timeout=60)
        resp.raise_for_status()

        if lower_src.endswith(VIDEO_EXTENSIONS):
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=True) as tmp_vid:
                tmp_vid.write(resp.content)
                tmp_vid.flush()
                return extract_video_keyframes_to_ram(tmp_vid.name)
        if lower_src.endswith(".pdf") or b"%PDF" in resp.content[:10]:
            candidate_pages = convert_from_bytes(resp.content, dpi=dpi, first_page=1, last_page=scan_window)
            return select_forensic_pdf_pages(candidate_pages, target_count=max_pages)
        return [Image.open(io.BytesIO(resp.content))]

    # Branch 2: Local archive file (.pdf, .jpg, .png, .mp4)
    if not os.path.exists(source):
        raise FileNotFoundError(f"Archive target not found at path: {source}")

    if lower_src.endswith(VIDEO_EXTENSIONS):
        return extract_video_keyframes_to_ram(source)
    if lower_src.endswith(".pdf"):
        candidate_pages = convert_from_path(source, dpi=dpi, first_page=1, last_page=scan_window)
        return select_forensic_pdf_pages(candidate_pages, target_count=max_pages)
    return [Image.open(source)]


def transcribe_audio_file(source: str) -> str:
    """
    Transcribes declassified .mp3/.wav audio tapes using Whisper via LiteLLM (Groq LPU).
    Why: Converts raw pilot/radar-room voice recordings into text before structured Pydantic parsing.
    """
    print(f"[*] Transcribing archival audio recording '{os.path.basename(source)}' via Whisper...")
    with open(source, "rb") as audio_file:
        resp = transcription(
            model="groq/whisper-large-v3-turbo",
            file=audio_file,
        )
    return str(resp.text)


# Hard ceiling on how much Whisper transcript we feed the 7B structurer.
# Why: a 15-minute tape transcribes to ~10k chars, which alone eats most of a 6GB-VRAM
# context window and leaves the model no room to close the JSON object.
MAX_TRANSCRIPT_PROMPT_CHARS = 6000


def condense_transcript(text: str, max_chars: int = MAX_TRANSCRIPT_PROMPT_CHARS) -> str:
    """Head+tail trim of an over-long transcript, with an explicit elision marker."""
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    head_chars = int(max_chars * 0.75)
    tail_chars = max_chars - head_chars
    elided = len(text) - max_chars
    return f"{text[:head_chars]} [... {elided} chars elided for context budget ...] {text[-tail_chars:]}"


def _strip_code_fences(raw: str) -> str:
    wrapped = raw.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", wrapped, re.S)
    return match.group(1) if match else wrapped


def _repair_json(raw: str) -> str:
    """Best-effort structural repair of truncated JSON (unclosed quote/braces)."""
    try:
        from json_repair import repair_json
    except ImportError:
        return raw
    try:
        repaired = repair_json(raw, return_objects=False)
        return repaired if isinstance(repaired, str) and repaired else raw
    except Exception:
        return raw


def _parse_contract(raw_json_str: str, nara_id: str) -> "BlackBudgetCemeterySchema | None":
    """Validate raw model output, falling back to a repaired copy. Returns None if both fail."""
    candidate = _strip_code_fences(str(raw_json_str or ""))
    attempts = (("raw", candidate), ("repaired", _repair_json(candidate)))
    for label, payload in attempts:
        try:
            record = BlackBudgetCemeterySchema.model_validate_json(payload)
        except ValidationError as exc:
            first_error = exc.errors()[0].get("msg", "validation error") if exc.errors() else "validation error"
            print(f"[~] {label} JSON rejected for {nara_id}: {first_error}")
            continue
        if label != "raw":
            print(f"[~] Recovered {nara_id} from repaired JSON.")
        return record
    return None


def build_json_template(nara_id: str) -> str:
    """Returns the flat JSON template used to guide 7B structured extraction."""
    return """{
  "nara_id": "%s",
  "document_title": "<extract specific operational case subject or intelligence headline>",
  "pristine_transcript": "<transcribe ALL narrative paragraphs, witness statements, radar/flight logs, and intelligence findings in full verbatim detail>",
  "sector_alpha": {
    "craft_type": "<disc | sphere | triangle | cylinder | tic-tac | v-shape | bright light | jellyfish | egg | unknown>",
    "occupant_type": "<biological or humanoid entities observed inside/near the anomaly, or 'none observed'>",
    "telemetry_matrix": {"speed_mph": "<extracted speed>", "total_sighting_duration": "<total duration of sighting>"},
    "latitude": null,
    "longitude": null
  },
  "sector_beta": {
    "cognitive_target_coordinates": null,
    "psychoactive_compounds": [],
    "linguistic_stress_score": 5
  },
  "sector_gamma": {
    "bureaucratic_routing": ["<official government or military agencies only, e.g. USAF, CAA, CIA, FBI, DIA, NSA>"],
    "redaction_fingerprint": "<solid black marker | whited out text | page scrub | audio bleep | none>",
    "historical_era": "<Wartime (1940-1945) | Cold War (1947-1991) | Modern (1992-Present)>"
  }
}""" % nara_id


def extract_document_intelligence(
    source: str,
    nara_id: str = "NARA-595466-09204",
    dpi: int = 150,
    max_pages: int = 1,
    # 11435 has never had a listener on this host; 11434 is the real Ollama port.
    ollama_base_url: str = "http://localhost:11434",
) -> BlackBudgetCemeterySchema:
    """
    Tri-Modal router: streams Documents (.pdf/.jpg), Video Keyframes (.mp4), or Audio Tapes (.mp3/.wav)
    into Qwen 2.5-VL (7B) / Whisper and returns a validated BlackBudgetCemeterySchema object.
    """
    json_template = build_json_template(nara_id)
    strict_rules = (
        "Strict Rules:\n"
        "1. DEEP FORENSIC TRANSCRIPTION: In 'pristine_transcript', transcribe EVERY narrative paragraph, "
        "incident description, witness account, radar log, and classified finding in full detail. Ignore "
        "empty form checkboxes or blank administrative boilerplate (keep pristine_transcript between 900 and 1800 characters so the JSON object closes cleanly). "
        "Escape newlines as \\n and never leave a string or brace unclosed.\n"
        "2. Replace all '<...>' placeholders with real facts from the source.\n"
        "3. DATE MATCHING: Check the year in the record (e.g., 1952) and pick the matching 'historical_era' range (1947-1991 is 'Cold War (1947-1991)').\n"
        "4. DYNAMIC SCORING: Change 'linguistic_stress_score' from 5 to an integer between 1 (calm report) and 10 (high urgency/alarm) based on incident severity.\n"
        "5. GEOSPATIAL: Replace null in 'latitude' and 'longitude' with the approximate decimal coordinates of the city/airport/base named in the record.\n"
        "6. OCCUPANTS: For 'occupant_type', ONLY describe biological or humanoid entities inside/exiting the anomalous craft itself (use 'none observed' if only lights/craft were seen, NEVER the human pilot or witness)."
    )

    content_payload: List[Dict[str, Any]]

    # Route A: Audio Recording (.mp3 / .wav) -> Whisper Transcription -> Qwen 7B Structuring
    if source.lower().endswith(AUDIO_EXTENSIONS):
        audio_transcript = condense_transcript(transcribe_audio_file(source))
        content_payload = [
            {
                "type": "text",
                "text": (
                    f"You are an elite forensic archival intelligence extractor.\n"
                    f"Below is the verbatim Whisper transcription of a declassified audio recording (nara_id: {nara_id}):\n\n"
                    f"--- AUDIO TRANSCRIPT ---\n{audio_transcript}\n------------------------\n\n"
                    f"Return ONLY a valid JSON object matching this template:\n{json_template}\n\n{strict_rules}"
                ),
            }
        ]
    # Route B: Visual Document (.pdf / .jpg / .png) or Motion Video (.mp4 / .mov) -> Qwen 2.5-VL (7B)
    else:
        print(f"[*] Loading '{os.path.basename(source)}' into RAM (max_pages={max_pages})...")
        pages = load_visual_pages_into_ram(source, dpi=dpi, max_pages=max_pages)
        content_payload = [
            {
                "type": "text",
                "text": (
                    f"You are an elite forensic archival intelligence extractor.\n"
                    f"Analyze this declassified visual record and return ONLY a valid JSON object matching this template:\n"
                    f"{json_template}\n\n{strict_rules}"
                ),
            }
        ]
        for idx, page_img in enumerate(pages, start=1):
            print(f"  -> Downscaling (1024px) & encoding stitched forensic frame {idx}/{len(pages)} into Base64 RAM buffer...")
            b64_img = pil_image_to_base64(page_img, max_dim=800)
            content_payload.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                }
            )

    print("[*] Dispatching tri-modal payload to Qwen 2.5-VL (7B) via LiteLLM...")
    response = completion(
        model="ollama_chat/qwen2.5vl:7b",
        messages=[{"role": "user", "content": content_payload}],
        api_base=ollama_base_url,
        response_format={"type": "json_object"},
        num_ctx=6144,
        max_tokens=2600,
        temperature=0.0,
        timeout=600,
    )

    raw_json_str = str(response.choices[0].message.content or "{}")
    record = _parse_contract(raw_json_str, nara_id)
    if record is not None:
        return record

    # Repair pass: re-ask once, with the same evidence but an explicit "close the object" contract.
    print(f"[~] First pass produced unusable JSON for {nara_id}; issuing compact repair prompt...")
    repair_payload: List[Dict[str, Any]] = list(content_payload) + [
        {
            "type": "text",
            "text": (
                "Your previous answer was truncated before the JSON closed, so it was rejected.\n"
                "Re-emit the SAME record as ONE compact, fully closed JSON object matching the template above.\n"
                "Hard limits: 'pristine_transcript' must be a single 600-900 character string with \\n escapes, "
                "no markdown fences, no commentary before or after the object, and every quote and brace closed."
            ),
        }
    ]
    repair_response = completion(
        model="ollama_chat/qwen2.5vl:7b",
        messages=[{"role": "user", "content": repair_payload}],
        api_base=ollama_base_url,
        response_format={"type": "json_object"},
        num_ctx=6144,
        max_tokens=2200,
        temperature=0.0,
        timeout=600,
    )

    repaired_str = str(repair_response.choices[0].message.content or "{}")
    record = _parse_contract(repaired_str, f"{nara_id} (repair pass)")
    if record is not None:
        return record

    raise ValueError(
        f"Structured extraction for {nara_id} failed after repair pass "
        f"(last output {len(repaired_str)} chars, unclosed/truncated JSON)."
    )


if __name__ == "__main__":
    nara_sample = PROJECT_ROOT / "data" / "raw" / "nara_595466" / "09204_2004_001_a.jpg"
    extracted_record = extract_document_intelligence(str(nara_sample), nara_id="NARA-595466-09204-001")
    print("\n[+] VALIDATED PYDANTIC v2 CONTRACT OUTPUT:")
    print(extracted_record.model_dump_json(indent=2))