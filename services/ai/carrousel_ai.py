import openai
import re
import logging


def generate_preset_ai(payload: dict):
    # prompt construit côté frontend
    prompt = payload.get("prompt", "")
    slides_count = payload.get("slides_count", 6)

    response = openai.chat.completions.create(
        model="gpt-6-luna",
        reasoning_effort="none",
        messages=[
            {"role": "system", "content": "Tu génères des carrousels structurés."},
            {"role": "user", "content": f"{prompt}\nNombre de slides : {slides_count}"}
        ],
    )
    logging.getLogger("uvicorn.error").info(
        "LGD_CARROUSEL operation=preset requested_model=gpt-6-luna returned_model=%s total_tokens=%s finish=%s",
        response.model, getattr(response.usage, "total_tokens", None), response.choices[0].finish_reason,
    )

    text = response.choices[0].message.content
    slides = parse_slides_from_text(text)
    if payload.get("mission_format") == "alex_v1":
        matches = re.findall(r"(?im)^\s*\*\*Slide\s+\d+\*\*\s*[:\-]?\s*(.*?)(?=^\s*\*\*Slide\s+\d+\*\*|\Z)", text or "", re.DOTALL)
        mission_slides = []
        for block in matches:
            lines = [line.strip().strip("*").strip() for line in block.splitlines() if line.strip()]
            if len(lines) >= 2:
                mission_slides.append({"title": lines[0], "text": "\n".join(lines[1:])})
        return {"title": "Carrousel IA", "slides": mission_slides}

    return {
        "title": "Carrousel IA",
        "slides": slides,
    }


def generate_background_ai(payload: dict):
    prompt = payload.get("prompt", "")

    if not prompt:
        return {"background": None}

    response = openai.chat.completions.create(
        model="gpt-6-luna",
        reasoning_effort="none",
        messages=[
            {"role": "system", "content": "Décris un background simple pour un carrousel."},
            {"role": "user", "content": prompt}
        ],
    )
    logging.getLogger("uvicorn.error").info(
        "LGD_CARROUSEL operation=background requested_model=gpt-6-luna returned_model=%s total_tokens=%s finish=%s",
        response.model, getattr(response.usage, "total_tokens", None), response.choices[0].finish_reason,
    )

    text = response.choices[0].message.content
    return {"background": text.strip()}


def generate_from_slides_ai(payload: dict):
    slides = payload.get("slides", [])
    title = payload.get("title", "Carrousel IA")

    enriched = []
    for s in slides:
        enriched.append({
            "title": s.get("title"),
            "json_layers": s.get("json_layers", "[]")
        })

    return {
        "title": title,
        "slides": enriched
    }


def parse_slides_from_text(text: str):
    regex = r"\*\*Slide \d+\*\*[:\-]?\s*(.*?)(?=\*\*Slide|\Z)"
    matches = re.findall(regex, text, re.DOTALL)

    slides = []
    for m in matches:
        slides.append({
            "title": "",
            "json_layers": "[]"
        })
    return slides
