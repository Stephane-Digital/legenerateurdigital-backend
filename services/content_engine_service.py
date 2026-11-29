# C:\LGD\legenerateurdigital_backend\services\content_engine_service.py

import os
import logging
from openai import OpenAI
from config.settings import settings

LGD_V3_ANGLE_MODES = [
    "mythe à déconstruire",
    "erreur fréquente de l'audience",
    "avant/après concret",
    "micro-histoire personnelle",
    "prise de conscience simple",
    "provocation intelligente mais crédible",
    "checklist utile",
    "objection retournée en opportunité",
]

LGD_V3_LEVEL_RULES = {
    "beginner": "Explique simplement, rassure, évite le jargon et donne une prochaine action évidente.",
    "intermediate": "Va droit au but, donne une stratégie claire et des exemples applicables.",
    "advanced": "Sois direct, dense, stratégique, sans pédagogie inutile.",
}

def _v3_infer_level(text: str) -> str:
    raw = str(text or "").lower()
    if any(word in raw for word in ["débutant", "je commence", "je débute", "simple", "pas technique"]):
        return "beginner"
    if any(word in raw for word in ["avancé", "expert", "scaler", "optimiser", "kpi", "funnel"]):
        return "advanced"
    return "intermediate"

def _v3_pick_angle(seed: str = "") -> str:
    import random
    if seed:
        random.seed(str(seed)[:80])
    return random.choice(LGD_V3_ANGLE_MODES)

# ============================================================
# INITIALISATION OPENAI (v1+)
# ============================================================

def _get_api_key() -> str:
    # Priorité: env > settings
    key = os.getenv("OPENAI_API_KEY", "").strip() or str(getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    return key


def _get_model(default: str = "gpt-4o-mini") -> str:
    # Tu peux override sans toucher au code :
    # OPENAI_MODEL=gpt-4o-mini
    # OPENAI_MODEL_REWRITE=gpt-4o-mini
    # OPENAI_MODEL_SUMMARY=gpt-4o-mini
    return (default or "gpt-4o-mini").strip()


def _client() -> OpenAI:
    api_key = _get_api_key()
    if not api_key:
        raise Exception("OPENAI_API_KEY manquante (dans .env ou settings)")
    return OpenAI(api_key=api_key)


def _extract_text(resp) -> str:
    try:
        out = (resp.choices[0].message.content or "").strip()
        return out
    except Exception:
        return ""


# ============================================================
# 🧠 GENERATE AI TEXT
# ============================================================
def generate_ai_text(
    prompt: str,
    tone: str = "default",
    language: str = "fr",
    temperature: float | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    max_tokens: int | None = None,
    *,
    model_override: str | None = None,
) -> str:
    """
    Génère un texte avec l'IA en fonction du prompt.
    Compatible openai>=1.0.0

    ✅ LGD FIX:
    - accepte temperature / top_p / frequency_penalty / presence_penalty sans casser les anciens appels
    - prompt système plus strict pour respecter les prompts spécialisés des modules
    """

    system_prompt = (
        "Tu es l'IA premium de Le Générateur Digital (LGD). "
        "Tu es spécialisée en marketing digital, copywriting direct response, storytelling, conversion et pédagogie business. "
        f"Tu écris toujours en langue : {language}. "
        f"Ton demandé : {tone}. "
        "Tu dois respecter strictement le prompt utilisateur, son format, ses contraintes et ses interdictions. "
        "Si le prompt utilisateur impose un format de sortie, tu ne dois rien ajouter hors de ce format. "
        "Si le prompt utilisateur impose un pronom, tu dois garder ce pronom partout sans mélanger TU et VOUS. "
        "Avant d'écrire, tu analyses silencieusement : offre, cible, douleur, désir, objection, promesse, preuve, CTA et contexte utilisateur. "
        "Tu ne montres jamais cette analyse. "
        "Tu produis uniquement le contenu final demandé. "
        "Évite le ton robotique, les formules génériques, les phrases toutes faites, les promesses irréalistes et les transitions scolaires. "
        "Tu écris de manière naturelle, crédible, concrète, premium et orientée conversion. "
        "Tu privilégies la cohérence avec l'offre et la situation utilisateur plutôt que le contenu motivationnel vague."
    )

    model = os.getenv("OPENAI_MODEL", "").strip() or os.getenv("OPENAI_MODEL_TEXT", "").strip() or "gpt-4o-mini"
    model = _get_model(model_override or model)

    # Réglages par défaut optimisés pour le copywriting LGD.
    temp = 0.82 if temperature is None else float(temperature)
    nucleus = 0.9 if top_p is None else float(top_p)
    freq = 0.4 if frequency_penalty is None else float(frequency_penalty)
    presence = 0.3 if presence_penalty is None else float(presence_penalty)
    tokens = 900 if max_tokens is None else int(max_tokens)

    try:
        client = _client()
        if model_override == "gpt-6-luna":
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                reasoning_effort="none",
                temperature=temp,
                max_completion_tokens=tokens,
            )
            logging.getLogger("uvicorn.error").info(
                "LGD_EMAILING requested_model=%s returned_model=%s total_tokens=%s finish=%s",
                model, getattr(response, "model", None),
                getattr(getattr(response, "usage", None), "total_tokens", None),
                getattr(response.choices[0], "finish_reason", None) if response.choices else None,
            )
        else:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                temperature=temp,
                top_p=nucleus,
                frequency_penalty=freq,
                presence_penalty=presence,
                max_tokens=tokens,
            )

        out = _extract_text(response)
        if not out:
            raise Exception("Réponse OpenAI vide")
        return out

    except Exception as e:
        raise Exception(f"Erreur AI Text: {str(e)}")


# ============================================================
# ✍️ REWRITE TEXT
# ============================================================
def rewrite_text(text: str, tone: str | None = None, max_length: int | None = None) -> str:
    """
    Réécrit un texte en version améliorée, plus claire et professionnelle.

    ✅ LGD FIX:
    - Supporte tone + max_length (optionnels) sans casser l'ancienne signature.
    - Compatible openai>=1.0.0
    """

    tone_txt = (tone or "").strip()
    max_len = int(max_length) if max_length is not None else None

    instr = (
        "Réécris ce texte en version LGD premium : plus humain, plus clair, plus orienté conversion, "
        "sans perdre le sens original. Améliore le hook, la fluidité, les bénéfices, le rythme et le CTA si présent. "
        "Ne copie pas mécaniquement : reformule proprement, avec une voix naturelle et crédible."
    )
    if tone_txt:
        instr += f" Adopte un ton: {tone_txt}."
    if max_len and max_len > 0:
        instr += f" Limite-toi à environ {max_len} caractères."

    user_prompt = f"{instr}\n\nTEXTE À RÉÉCRIRE :\n{text}"

    # Modèle configurable sans toucher au code
    model = os.getenv("OPENAI_MODEL_REWRITE", "").strip() or os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
    model = _get_model(model)

    try:
        client = _client()
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "Tu es un copywriter senior LGD. Tu transformes un texte brut en version premium, humaine, persuasive et originale, sans copier ni surpromettre."},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.7,
            max_tokens=300,
        )

        out = _extract_text(response)
        if not out:
            raise Exception("Réponse OpenAI vide")
        return out

    except Exception as e:
        raise Exception(f"Erreur Rewrite: {str(e)}")


# ============================================================
# 📝 SUMMARIZE TEXT
# ============================================================
def summarize_text(text: str) -> str:
    """
    Produit un résumé clair et concis du texte fourni.
    Compatible openai>=1.0.0
    """
    prompt = f"Résume ce texte en 5 lignes maximum :\n\n{text}"

    # Modèle configurable sans toucher au code
    model = os.getenv("OPENAI_MODEL_SUMMARY", "").strip() or os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
    model = _get_model(model)

    try:
        client = _client()
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "Tu es un assistant expert en synthèse."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.6,
            max_tokens=200,
        )

        out = _extract_text(response)
        if not out:
            raise Exception("Réponse OpenAI vide")
        return out

    except Exception as e:
        raise Exception(f"Erreur Résumé: {str(e)}")


# ============================================================
# 📣 GENERATE SOCIAL CAPTION
# ============================================================
def generate_social_caption(
    *,
    prompt: str | None = None,
    brief: str | None = None,
    network: str | None = None,
    tone: str | None = None,
    objective: str | None = None,
    audience: str | None = None,
    brand_name: str | None = None,
    offer_name: str | None = None,
    language: str = "fr",
    media_type: str | None = None,
    post_type: str | None = None,
    context: str | None = None,
    existing_caption: str | None = None,
    include_hashtags: bool = False,
    include_cta: bool = False,
) -> str:
    """
    Génère une légende/caption prête à publier pour les réseaux sociaux.

    Objectif LGD:
    - réponse simple à brancher dans AssistedPublishModal
    - caption premium, claire, naturelle, orientée conversion
    - hashtags/CTA optionnels selon les boutons frontend
    """

    parts = [
        str(prompt or "").strip(),
        str(brief or "").strip(),
        str(context or "").strip(),
        str(existing_caption or "").strip(),
        str(objective or "").strip(),
        str(audience or "").strip(),
        str(brand_name or "").strip(),
        str(offer_name or "").strip(),
    ]
    if not any(parts):
        raise ValueError("Aucun contexte fourni pour générer la caption.")

    network_txt = (network or "réseau social").strip()
    tone_txt = (tone or "premium, humain et engageant").strip()
    objective_txt = (objective or "engager et convertir").strip()
    audience_txt = (audience or "audience froide ou tiède").strip()
    brand_txt = (brand_name or "LGD").strip()
    offer_txt = (offer_name or "offre").strip()
    media_txt = (media_type or "publication").strip()
    post_type_txt = (post_type or "post").strip()
    lang = (language or "fr").strip()

    system_prompt = (
        "Tu es le Social Content Strategist premium de Le Générateur Digital (LGD). "
        "Tu crées des captions originales qui analysent silencieusement l'audience, l'angle, la promesse, "
        "l'objection et le format du réseau avant d'écrire. "
        "Tu rédiges des contenus naturels, humains, rythmés, concrets, avec une mécanique de conversion claire "
        "sans ressembler à une IA générique. "
        f"Tu écris toujours en {lang}. "
        "Ne renvoie que la caption finale, sans titre, sans explication, sans JSON, sans balises markdown. "
        "Ne copie jamais mot à mot une base existante : transforme l'angle et reformule complètement."
    )

    instruction_blocks = [
        f"Réseau: {network_txt}",
        f"Ton: {tone_txt}",
        f"Objectif: {objective_txt}",
        f"Audience: {audience_txt}",
        f"Marque: {brand_txt}",
        f"Offre: {offer_txt}",
        f"Type de contenu: {post_type_txt}",
        f"Type de média: {media_txt}",
    ]

    content_blocks = []
    if prompt:
        content_blocks.append(f"Prompt principal:\n{str(prompt).strip()}")
    if brief:
        content_blocks.append(f"Brief:\n{str(brief).strip()}")
    if context:
        content_blocks.append(f"Contexte additionnel:\n{str(context).strip()}")
    if existing_caption:
        content_blocks.append(
            f"Base existante à améliorer/régénérer sans la recopier mot à mot:\n{str(existing_caption).strip()}"
        )

    v3_seed = " ".join(parts)
    v3_level = _v3_infer_level(v3_seed)
    v3_angle = _v3_pick_angle(v3_seed)
    option_lines = [
        "Longueur cible: entre 80 et 220 mots maximum selon le sujet.",
        "Structure: hook fort dès la première ligne, tension/problème, valeur concrète, transition, fin propre.",
        f"Angle viral intelligent à utiliser: {v3_angle}.",
        f"Niveau utilisateur détecté: {v3_level}. Règle: {LGD_V3_LEVEL_RULES.get(v3_level, LGD_V3_LEVEL_RULES['intermediate'])}",
        "Ajoute une micro-rupture ou un angle original pour éviter le contenu plat.",
        "Évite les emojis excessifs, les formulations génériques et les phrases trop longues.",
        "Privilégie le 'tu' si le contexte le permet, sinon reste premium et direct.",
    ]
    if include_hashtags:
        option_lines.append("Ajoute 5 à 10 hashtags pertinents en fin de caption.")
    else:
        option_lines.append("N'ajoute aucun hashtag.")

    if include_cta:
        option_lines.append("Ajoute un CTA discret, premium et orienté action en fin de caption.")
    else:
        option_lines.append("N'ajoute pas de CTA explicite.")

    user_prompt = (
        "Génère une caption sociale prête à publier.\n\n"
        + "\n".join(instruction_blocks)
        + "\n\n"
        + "\n\n".join(content_blocks)
        + "\n\nContraintes:\n- "
        + "\n- ".join(option_lines)
    )

    model = "gpt-6-luna"

    try:
        client = _client()
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.9,
            reasoning_effort="none",
            max_completion_tokens=500,
        )

        logging.getLogger("uvicorn.error").info(
            "LGD_CAPTION requested_model=%s returned_model=%s total_tokens=%s finish=%s",
            model, getattr(response, "model", None),
            getattr(getattr(response, "usage", None), "total_tokens", None),
            getattr(response.choices[0], "finish_reason", None) if response.choices else None,
        )
        out = _extract_text(response)
        out = (out or "").strip().strip('"').strip()
        if not out:
            raise Exception("Réponse OpenAI vide")
        return out

    except Exception as e:
        raise Exception(f"Erreur Caption IA: {str(e)}")
