def build_listing_prompt(details: dict, language: str = "English") -> str:
    """
    Builds the prompt for GPT-4o.
    Returns 3 formats separated by markers so app.py can split them into tabs.

    Output format:
    [Full listing here]
    ---WHATSAPP---
    [WhatsApp message here]
    ---EMAIL---
    [Email template here]
    """

    amenities_str = ", ".join(details.get("amenities", []))

    # Sanitise inputs to prevent prompt injection and runaway costs
    def sanitise(text: str, max_len: int = 200) -> str:
        return str(text).strip()[:max_len]

    # Include photo description if the agent uploaded a photo
    photo_section = ""
    if details.get("photo_description"):
        photo_section = f"\nPhoto description: {sanitise(details['photo_description'], 400)}"

    prompt = f"""You are an expert Indian real estate agent with 10 years of experience
selling properties in {sanitise(details['location'])}.{photo_section}

Write a professional property listing in {language} for:

Property Type: {sanitise(details['type'], 100)}
Location: {sanitise(details['location'])}
Area: {sanitise(details['area'], 50)} sqft
Price: Rs {sanitise(details['price'], 100)}
Amenities: {sanitise(amenities_str, 300)}
Floor: {sanitise(details.get('floor', 'Not specified'), 100)}
Facing: {sanitise(details.get('facing', 'Not specified'), 50)}

Return EXACTLY this structure with the separator lines included:

A compelling headline (max 10 words)

Three key highlights (one line each, start with checkmark emoji)

A description paragraph (exactly 80-100 words, highlight location benefits,
mention photo details if provided)

---WHATSAPP---
A WhatsApp-ready message (max 50 words, include price, location, 1 emoji,
end with: Call/WhatsApp me for site visit!)

---EMAIL---
Subject: [write subject line here]

Dear [Buyer Name],

[3 paragraph email: intro with key selling points, property details,
call to action with your contact]

Best regards,
[Agent Name]
PropScribe Realty

Tone: Professional, warm, urgent. No cliches like 'dream home' or 'prime location'.
Write entirely in {language}. If Hindi or Marathi, use proper Devanagari script."""

    return prompt


def build_comparison_prompt(prop1: dict, prop2: dict) -> str:
    """Bonus: Compare two properties side by side (for future use)"""
    return f"""Compare these two properties for a buyer and recommend which
is the better investment. Property 1: {prop1}. Property 2: {prop2}.
Give 3 specific reasons for your recommendation."""

import base64
import logging
import os

import openai
import requests

# ── Logging setup ────────────────────────────────────────────
# Prints timestamped logs to terminal so you can see what is happening
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
logger = logging.getLogger(__name__)

# ── Provider clients ─────────────────────────────────────────
# Supports both OpenAI keys (sk-...) and Google AI Studio / Gemini keys
# (GEMINI_API_KEY, or an AQ. / AIza... key stored in OPENAI_API_KEY).
_openai_client = None
_openai_client_key = None


def _clean_key(val):
    if not val:
        return ""
    return val.strip().strip('"').strip("'")


def _resolve_provider():
    gemini_key = _clean_key(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    if gemini_key:
        return "gemini", gemini_key

    openai_key = _clean_key(os.getenv("OPENAI_API_KEY"))
    if openai_key:
        if openai_key.startswith("AQ.") or openai_key.startswith("AIza"):
            return "gemini", openai_key
        return "openai", openai_key

    return None, None


def _get_openai_client(api_key: str):
    global _openai_client, _openai_client_key
    if _openai_client is None or _openai_client_key != api_key:
        _openai_client = openai.OpenAI(api_key=api_key)
        _openai_client_key = api_key
    return _openai_client


def _gemini_error_summary(resp) -> str:
    try:
        err = (resp.json() or {}).get("error") or {}
        msg = err.get("message") or ""
        status = err.get("status") or ""
        summary = f"{status}: {msg}" if status and msg else (msg or status)
    except Exception:
        summary = ""
    return summary.strip()[:220]


def _gemini_generate(api_key: str, parts: list, *, system_text: str = "", max_tokens: int = 1000, temperature: float = 0.7, timeout: int = 30) -> str:
    configured_model = _clean_key(os.getenv("GEMINI_MODEL"))
    models_to_try = [configured_model] if configured_model else [
        "gemini-flash-latest",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
    ]

    # Newer Gemini Flash models spend part of maxOutputTokens on thinking tokens,
    # so give generous headroom to avoid empty outputs.
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "maxOutputTokens": max(max_tokens, 2500),
            "temperature": temperature,
        },
    }
    if system_text:
        payload["system_instruction"] = {"parts": [{"text": system_text}]}

    last_error = None
    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        resp = requests.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            json=payload,
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                reason = ((data.get("promptFeedback") or {}).get("blockReason")) or "no candidates"
                raise RuntimeError(f"Gemini returned no content ({reason}).")
            candidate = candidates[0]
            out_parts = (candidate.get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in out_parts if not p.get("thought")).strip()
            if not text:
                finish = candidate.get("finishReason") or "empty"
                raise RuntimeError(f"Gemini returned empty text (finishReason={finish}, model={model}).")
            return text

        body = resp.text[:500]
        summary = _gemini_error_summary(resp)
        logger.error("Gemini API error %s (model=%s): %s", resp.status_code, model, body)
        if resp.status_code in (401, 403) or "API_KEY_INVALID" in body:
            raise PermissionError("Invalid API key. Check your environment variables.")
        if resp.status_code == 429:
            raise RuntimeError("RATE_LIMIT")
        last_error = f"Gemini HTTP {resp.status_code} ({model})" + (f": {summary}" if summary else "")
        if resp.status_code == 404 and model != models_to_try[-1]:
            continue
        raise RuntimeError(last_error)

    raise RuntimeError(last_error or "Gemini request failed.")


def generate_listing(details: dict, language: str = "English") -> str:
    """
    Takes property details as a dictionary and returns a formatted
    listing string generated by GPT-4o.

    Fixes applied vs original:
    - Added timeout=30 to prevent indefinite hanging
    - max_tokens is now language-aware (Hindi/Marathi need more tokens)
    - Added APITimeoutError handler
    - Added logging for every call and every error

    Args:
        details: dict with keys: type, location, area, price, amenities,
                 floor, facing, photo_description
        language: "English", "Hindi", or "Marathi"

    Returns:
        str: The generated property listing text
    """
    logger.info(f"Generating listing | location={details.get('location')} | lang={language}")

    prompt = build_listing_prompt(details, language)

    # Hindi and Marathi use more tokens per character (Devanagari script)
    # 1000 tokens is enough for English, 1500 for Indian languages
    max_tok = 1500 if language in ["Hindi", "Marathi"] else 1000

    try:
        provider, api_key = _resolve_provider()
        if not provider:
            raise ValueError("No API key configured. Set GEMINI_API_KEY or OPENAI_API_KEY on the server.")

        if provider == "gemini":
            content = _gemini_generate(
                api_key,
                [{"text": prompt}],
                system_text="You are a professional Indian real estate agent.",
                max_tokens=max_tok,
                temperature=0.7,
                timeout=30,
            )
            logger.info("Listing generated successfully via Gemini")
            return content

        client = _get_openai_client(api_key)
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "system",
                    "content": "You are a professional Indian real estate agent."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            max_tokens=max_tok,
            temperature=0.7,
            timeout=30,  # raises APITimeoutError if OpenAI takes more than 30s
        )

        logger.info("Listing generated successfully via OpenAI")
        return response.choices[0].message.content

    except ValueError as e:
        logger.error(str(e))
        return f"Error: {str(e)}"

    except (PermissionError, openai.AuthenticationError):
        logger.error("Authentication failed — API key is invalid")
        return "Error: Invalid API key. Check your environment variables."

    except openai.RateLimitError:
        logger.warning("Rate limit hit")
        return "Error: API rate limit hit. Wait 60 seconds and try again."

    except (requests.Timeout, openai.APITimeoutError):
        logger.warning("API call timed out after 30 seconds")
        return "Error: Request timed out. Please try again in 30 seconds."

    except RuntimeError as e:
        if str(e) == "RATE_LIMIT":
            return "Error: API rate limit hit. Wait 60 seconds and try again."
        logger.error(f"Provider error in generate_listing: {e}", exc_info=True)
        return f"Error: {str(e)}"

    except Exception as e:
        logger.error(f"Unexpected error in generate_listing: {e}", exc_info=True)
        return "Error: Unable to generate listing right now. Please try again."


def describe_image(image_bytes: bytes, file_type: str = "image/jpeg") -> str:
    """
    Sends a property photo to GPT-4o Vision and returns a 2-3 sentence
    description that gets injected into the listing prompt.

    Fixes applied vs original:
    - file_type parameter added — correctly handles PNG vs JPEG
    - Added timeout=20
    - Added logging

    Args:
        image_bytes: raw bytes of the uploaded photo
        file_type: MIME type string e.g. "image/jpeg" or "image/png"
                   Pass photo.type from Streamlit's UploadedFile object

    Returns:
        str: visual description, or "" if it fails (listing still generates)
    """
    if not image_bytes:
        logger.warning("describe_image called with empty bytes — skipping")
        return ""

    logger.info(f"Describing image | type={file_type} | size={len(image_bytes)} bytes")

    # Convert image bytes to base64 string for the API
    image_b64 = base64.b64encode(image_bytes).decode("utf-8")

    # Use the correct MIME type — was hardcoded as jpeg before (Bug #7 fix)
    mime = file_type if file_type.startswith("image/") else "image/jpeg"

    vision_prompt = """Describe this property photo in 2-3 sentences for a real estate listing.
Focus on: room type, flooring material, lighting quality, key features or fixtures, and overall condition.
Be specific and factual. No exaggeration. Example style:
'Spacious living room with vitrified tile flooring and large east-facing windows
providing ample natural light. Features a false ceiling with recessed lighting and
a modular TV unit with storage.'"""

    try:
        provider, api_key = _resolve_provider()
        if not provider:
            return ""

        if provider == "gemini":
            description = _gemini_generate(
                api_key,
                [
                    {"text": vision_prompt},
                    {"inline_data": {"mime_type": mime, "data": image_b64}},
                ],
                max_tokens=150,
                temperature=0.4,
                timeout=20,
            )
            logger.info("Image described successfully via Gemini")
            return description

        client = _get_openai_client(api_key)
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": vision_prompt
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime};base64,{image_b64}"
                        }
                    }
                ]
            }],
            max_tokens=150,
            timeout=20,
        )

        description = response.choices[0].message.content
        logger.info("Image described successfully via OpenAI")
        return description

    except Exception as e:
        # If image description fails for any reason, return empty string
        # The listing will still generate — just without visual details
        logger.warning(f"Image description failed: {e}")
        return ""


def generate_listing_batch(properties: list, language: str = "English") -> list:
    """
    Generate listings for multiple properties with rate limit protection.

    Fixes applied vs original:
    - Added sleep between requests to prevent rate limit errors
    - Returns list of dicts with success/error status per item
      instead of raw strings (so caller can tell which ones failed)

    Args:
        properties: list of property detail dicts
        language: output language for all listings

    Returns:
        list of dicts: [{"success": True, "listing": "..."}, {"success": False, "error": "..."}]
    """
    import time

    results = []

    for i, prop in enumerate(properties):
        logger.info(f"Batch: generating {i+1} of {len(properties)}")
        listing = generate_listing(prop, language)

        if listing.startswith("Error:"):
            results.append({"success": False, "error": listing, "property": prop})
        else:
            results.append({"success": True, "listing": listing, "property": prop})

        # Wait between requests to avoid rate limits
        # Skip the wait after the last item
        if i < len(properties) - 1:
            logger.info("Batch: waiting 5 seconds before next request")
            time.sleep(5)

    return results