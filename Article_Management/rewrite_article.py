import os
import re
import html
import json
import time
import logging
import threading
import unicodedata
from typing import List
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
from fastapi import APIRouter, HTTPException, Depends
from google import genai
from google.genai import types
from database import SessionLocal
from models import Article
from Authentication.admin_auth import verify_admin

logger = logging.getLogger(__name__)
router = APIRouter()
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)

# Model configuration
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_FALLBACK_MODELS",
        os.getenv("GEMINI_FALLBACK_MODEL", "gemini-4-hydrogen,gemini-3.8-flash,gemini-3.6-flash"),
    ).split(",")
    if m.strip()
]
PER_CALL_TIMEOUT_MS = int(os.getenv("GEMINI_TIMEOUT_MS", "60000"))
MAX_TRANSIENT_ERRORS_PER_MODEL = int(os.getenv("GEMINI_MAX_TRANSIENT_PER_MODEL", "2"))

def _load_gemini_keys():
    keys = []
    for env_name, value in os.environ.items():
        if env_name.startswith("GEMINI_API_KEY_") and value and value.strip():
            suffix = env_name.removeprefix("GEMINI_API_KEY_")
            keys.append((f"KEY_{suffix}", value.strip(), suffix))
    keys.sort(key=lambda item: (0, int(item[2])) if item[2].isdigit() else (1, item[2]))
    return [(name, val) for name, val, _ in keys]

GEMINI_KEYS = _load_gemini_keys()

# Thread safety lock for in-flight requests
_in_flight_lock = threading.Lock()
_in_flight_articles = set()
_rewrite_jobs = {}

ALLOWED_TAGS = {"p", "br", "b", "i", "strong", "em", "ul", "ol", "li", "blockquote"}


# ==========================================
# 1. Pydantic Schemas for Structured Output
# ==========================================

class RewriteResponse(BaseModel):
    titles: List[str] = Field(
        min_length=4,
        max_length=4,
        description=(
            "Exactly 4 distinct, grammatically INCOMPLETE Malayalam newsdesk titles (elliptical, "
            "verbless or non-finite headline segments joined by ':', ';', or ','—never complete prose "
            "sentences ending in finite verbs), derived strictly from ONLY the first paragraph and "
            "anchored to the source title."
        )
    )
    paragraph_plan: List[str] = Field(
        description=(
            "Internal structural outline generated BEFORE writing 'content': list the planned output "
            "paragraphs with a reorganized thematic flow and reordered internal points (for multi-paragraph "
            "sources, explicitly regroup or reorder points across body paragraphs after the lead rather than "
            "matching the source paragraph-by-paragraph), ensuring every source fact, named entity, "
            "acronym, number, and qualifier is assigned to a paragraph."
        )
    )
    content: str = Field(
        description="Restructured and rewritten Malayalam news article in clean HTML paragraphs (<p>) strictly following 'paragraph_plan'."
    )


class AuditReport(BaseModel):
    verification_notes: str = Field(
        description=(
            "Step-by-step audit BEFORE deciding 'has_faults': (1) list every named person/entity, "
            "short-form acronym, discrete number, and key qualifier in the source and verify each "
            "appears intact and unexpanded in the draft; (2) check all 4 draft titles for finite verbs, "
            "Paragraph 1 exclusivity, conflation, or 4+ copied words; (3) compare draft paragraph/sentence "
            "progression against the source for 1-to-1 mirroring."
        )
    )
    has_faults: bool = Field(
        description="True ONLY if concrete numbers/names/qualifiers were dropped, acronyms were expanded, Latin-script words were used, ungrounded details were added, source titles were conflated/altered/copied, or any paragraph/sentence was copied nearly verbatim or mirrored 1-to-1 from the source."
    )
    specific_faults: List[str] = Field(
        default_factory=list,
        description="Precise list of specific factual errors, dropped numbers/actors/qualifiers, expanded acronyms, Latin-script words, ungrounded details, headline defects, or verbatim/1-to-1 mirrored passages that must be patched."
    )


# ==========================================
# 2. Text and HTML Sanitization
# ==========================================

def clean_html_noise(raw_html: str) -> str:
    """Removes scripts, styles, and non-content noise while preserving article HTML tags (including <p>, <a>, etc.)."""
    cleaned = re.sub(r"[\u200b\ufeff]", "", raw_html or "")
    soup = BeautifulSoup(cleaned, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe", "header", "footer", "nav", "svg", "figure"]):
        tag.decompose()
    return str(soup).strip()


def sanitize_html(raw_html: str) -> str:
    """Sanitizes HTML content, stripping out disallowed tags and all attributes."""
    soup = BeautifulSoup(raw_html or "", "html.parser")
    for tag in soup.find_all(True):
        if tag.name not in ALLOWED_TAGS:
            tag.unwrap()
        else:
            tag.attrs = {}
    return "".join(str(c) for c in soup.contents).strip()


def verify_and_clean_output(data: RewriteResponse) -> dict:
    """Sanitizes headlines, normalizes Unicode, and cleans HTML body."""
    cleaned_titles = []
    seen = set()

    for t in data.titles:
        t_norm = unicodedata.normalize("NFC", t)
        clean_t = re.sub(r"<[^>]*>", "", t_norm).strip()
        clean_t = re.sub(r"^(?:[0-9]{1,2}[.)\]]\s*|[#*\-•]\s*)", "", clean_t).strip()

        if not clean_t or clean_t in seen:
            continue

        seen.add(clean_t)
        cleaned_titles.append(clean_t)

    while len(cleaned_titles) < 4:
        fallback = cleaned_titles[0] if cleaned_titles else "പ്രധാന വാർത്തകൾ"
        cleaned_titles.append(f"{fallback} - കൂടുതൽ വിവരങ്ങൾ")

    content_norm = unicodedata.normalize("NFC", data.content)
    sanitized_content = sanitize_html(content_norm)
    if not sanitized_content:
        raise ValueError("Rewritten content cannot be empty.")

    return {
        "titles": cleaned_titles[:4],
        "content": sanitized_content,
    }


def _make_generation_config(
    system_instruction: str,
    response_schema,
    max_output_tokens: int,
    temperature: float,
    thinking_level: str,
    model_name: str = GEMINI_MODEL,
) -> types.GenerateContentConfig:
    """Builds a model-compatible GenerateContentConfig for Gemini 2.5 vs Gemini 3+/4+."""
    kwargs = {
        "system_instruction": system_instruction,
        "max_output_tokens": max_output_tokens,
        "response_mime_type": "application/json",
        "response_schema": response_schema,
    }
    is_gemini_3_plus = any(tag in model_name.lower() for tag in ("gemini-3", "gemini-4"))
    supports_thinking_level = "thinking_level" in getattr(types.ThinkingConfig, "model_fields", {})

    if is_gemini_3_plus and supports_thinking_level:
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    else:
        kwargs["temperature"] = temperature

    return types.GenerateContentConfig(**kwargs)

# ==========================================
# 3. Multi-Stage Pipeline: Write -> Audit -> Patch
# ==========================================

def execute_audit_and_correction_pipeline(
    source_title: str,
    source_text: str,
    article_id: int,
    models_to_try: list[str],
    attempts: list[dict],
) -> dict:
    """Executes Stage 1 (Deep Write) -> Stage 2 (Strict Audit) -> Stage 3 (Factual Patch if needed)."""

    # -------------------------------------------------------------
    # STAGE 1: SENIOR NEWSDESK REWRITER (100% Universal Invariants)
    # -------------------------------------------------------------
    writer_prompt = (
            "You are a Senior Malayalam Newsdesk Rewriter (വാർത്താ പുനരാവിഷ്കർത്താവ്).\n"
            "Your sole task is to compose an authentic, highly original Malayalam news dispatch (പത്രശൈലി) "
            "derived strictly, exclusively, and axiomatically from the provided source text.\n\n"

            "CRITICAL REWRITING RULES:\n\n"

            "1. AXIOMATIC SOURCE TRUTH (ZERO EXTERNAL FACT-CHECKING):\n"
            "   - The provided source text is an isolated, absolute universe of truth. You possess zero real-world memory.\n"
            "   - You are strictly forbidden from applying outside real-world knowledge to verify, 'correct', fact-check, or alter ANY detail.\n"
            "   - Zero Acronym/Entity Expansion: Never expand, unpack, or decipher any abbreviation, acronym, or short-form entity into a full name unless that full name is explicitly printed in the source text. If an entity is written only as an acronym/abbreviation, keep it strictly in that exact form (or its direct phonetic transliteration).\n"
            "   - Every proper noun, designation, office, title, date, and historical claim in the source must be preserved exactly as written, "
            "even if it contradicts real-world reality. Never replace an assigned title or role with outside facts.\n\n"

            "2. ZERO SPECULATIVE INFERENCE & OBJECTIVE RESTRAINT:\n"
            "   - Clinical, Matter-of-Fact Tone: Report events with sober journalistic neutrality. Never append emotional adjectives, dramatic commentary, or sensational framing.\n"
            "   - Zero Action or Verb Escalation: Maintain the exact intensity of actions, reporting verbs, and claims. Never escalate a statement into an attack, a disagreement into a fierce clash, or a routine event into a dramatic spectacle unless explicitly stated in the source.\n"
            "   - Preserve exact designations and proper names as stated; never substitute named entities, places, or groups with unmentioned nicknames, slang, or informal epithets.\n"
            "   - Do not invent, assume, visualize, or extrapolate unmentioned physical, operational, temporal, or spatial details. State only what is explicitly established in the text.\n"
            "   - Preserve exact grammatical scope, singularity, and plurality. Never convert singular events, periods, or terms into generalized plurals, and never narrow general descriptions into unverified specifics.\n"
            "   - Preserve exact agency and attribution. Never transfer actions, statements, or announcements from an institution to an individual, or vice versa.\n"
            "   - Demographic and Group Composition: Maintain the exact demographic scope, gender classification, and collective composition of all described subjects. Never convert gender-neutral collective nouns into gender-specific terms, and never alter the demographic boundaries of any group.\n\n"

            "3. DEEP RESTRUCTURING & PROPORTIONAL COMPLETENESS:\n"
            "   - Apply deep restructuring uniformly across EVERY paragraph from start to finish. Never rewrite only the opening paragraph and copy subsequent paragraphs verbatim or near-verbatim.\n"
            "   - Break 1-to-1 sentence and paragraph alignment: First design 'paragraph_plan' to reorganize the article's flow, then write 'content' from that plan. Do NOT walk through the source text sentence-by-sentence in the same left-to-right progression, and do NOT map source '<p>' blocks 1-to-1. For multi-paragraph sources (3+ paragraphs), actively alter paragraph boundaries and thematic sequence after the lead (e.g., grouping primary actions/demands together and shifting background/impact context, or changing paragraph count and entry points—never mirroring Source P2 into Draft P2 and Source P3 into Draft P3). Within every multi-sentence paragraph, reorder the sequence of sentences/facts (starting paragraphs from a different substantive point than the source opening while preserving the dateline in Paragraph 1 and causal/chronological clarity).\n"
            "   - Never copy clauses verbatim or reuse 4 or more consecutive words from any source sentence (excluding proper nouns, entity names, direct quotes, and exact numbers).\n"
            "   - Restructure syntax, invert clause orders, vary sentence openings (alternating naturally between actor-led, context-led, and outcome-led constructions), split or consolidate sentences, and use equivalent-intensity journalistic phrasing in active, flowing Malayalam. Never fake originality by keeping the source's sentence sequence while merely swapping synonyms, inventing awkward coinages, or padding repetitive auxiliary verb endings.\n"
            "   - Format the body into clean HTML paragraphs (<p>) proportional to the length and depth of the source material. Never omit substantive points, temporal markers, specific classifications or scope qualifiers, secondary context, qualifying conditions, or distinct statements merely to shorten the text. When the source contains an itemized list or enumeration of proper nouns and attributes, preserve every listed item accurately while freshly rephrasing the introductory framing or HTML list structure.\n"
            "   - Never drop or generalize specific background anecdotes, defining historical milestones, or illustrative traits into vague generic descriptions; retain concrete details while freshly rephrasing their syntax.\n\n"

            "4. PROPER NOUN & ACTOR COMPLETENESS:\n"
            "   - Every named person, organization, and actor present in the source MUST be explicitly named in the output. Never omit a person's name or reduce them solely to their title.\n\n"

            "5. NUMERICAL & QUANTITATIVE FIDELITY (ARABIC DIGITS):\n"
            "   - Preserve every discrete numerical figure with 100% precision strictly in standard Arabic digits without exception.\n"
            "   - Exhaustive Numerical Retention: In any sequence, list, or statement containing multiple figures, every individual number must be explicitly retained. Never omit an intermediate value, baseline count, or qualifying quantity.\n"
            "   - Never convert digits into spelled-out Malayalam words under any circumstances.\n"
            "   - Never generalize, round off, or substitute exact figures with descriptive words.\n\n"

            "6. DATELINE PRESERVATION:\n"
            "   - If the source begins with a reporting location, preserve it strictly as an isolated bold prefix in Malayalam at the very start of the first paragraph (format: '<p><b>[Location]:</b> ...</p>'). Never absorb it into the sentence grammar.\n"
            "   - If the source does NOT begin with a reporting location, do NOT invent, assume, or add any dateline prefix.\n\n"

            "7. PURE MALAYALAM DICTION: Never use unquoted English words written in Latin script anywhere within the Malayalam text. Always express concepts using standard, authentic Malayalam journalistic vocabulary.\n\n"

            "HEADLINE REQUIREMENTS (UNIVERSAL INCOMPLETE MALAYALAM HEADLINE STYLE):\n"
            "- Provide exactly 4 genuinely distinct Malayalam news titles in 'titles'—never produce 4 minor word-order permutations of the same title.\n"
            "- STRICT SOURCE SCOPE (FIRST PARAGRAPH + SOURCE TITLE ONLY):\n"
            "  * Lead-Paragraph Exclusivity: Draw all facts, names, figures, quotes, and details STRICTLY AND EXCLUSIVELY from the opening lead paragraph (first substantive paragraph) of the Source Content and the Source Title. Never pull details from the second paragraph or later sections.\n"
            "  * Source-Title Anchoring: Every title MUST remain directly related to the central subject, event, and editorial focus of the 'Source Title'.\n"
            "  * Preserve Key Expressions: If the Source Title or opening paragraph highlights a specific quote, phrase, or defining term, retain it accurately rather than replacing it with a vague generic label.\n"
            "- GRAMMATICALLY INCOMPLETE (ELLIPTICAL) HEADLINE SYNTAX:\n"
            "  * Write grammatically INCOMPLETE Malayalam newsdesk titles—never write complete prose sentences.\n"
            "  * OMIT FINITE VERBS: Deliberately drop sentence-ending finite verbs, tense-marked action verbs, and copulas (such as 'ചെയ്തു', 'പറഞ്ഞു', 'ആണ്', 'ഉണ്ട്', 'ഉണ്ടായി', 'ആയി', 'നൽകി', 'നടത്തി', 'അറിയിച്ചു', 'വ്യക്തമാക്കി').\n"
            "  * Construct titles from clipped, verbless, or non-finite headline segments joined cleanly with ':', ';', or ','—carrying full lead context from Paragraph 1 without ever completing the sentence grammatically.\n"
            "  * Natural Malayalam Idiom (NO Robotic Noun-Stacking): Prefer 2 balanced, naturally connected clauses joined by ';' or ':' rather than 3 disconnected noun tags ('A: B; C'). Never force awkward bare verbal nouns directly onto proper nouns or omit essential possessive/case/participial links; use natural Malayalam relational connectors (such as '-ഉടെ', '-ഇയതിൽ', '-ഇയതിന് പിന്നാലെ', '-ആൻ', '-ഉമായി', '-എന്ന്') inside clauses while keeping the ending incomplete.\n"
            "  * Terminate headlines or clauses only on natural incomplete Malayalam headline anchors (choose whichever fits the story):\n"
            "    - Nominal ending: stopping on a noun or noun phrase without a closing verb.\n"
            "    - Locative/state ending ('-ഇൽ'): stopping on a state or location noun without a linking verb.\n"
            "    - Comitative ending ('-ഉമായി' + subject): pairing a move/stand/development with the actor without a verb.\n"
            "    - Non-finite participial phrase + subject: using a non-finite verb form leading into the actor without a finite verb.\n"
            "    - Elliptical attribution/quote: attributing a statement or direct quote without a reporting verb.\n"
            "- FOUR DISTINCT UNIVERSAL ANGLES (ADAPT TO THE STORY, ALL FROM PARAGRAPH 1 + SOURCE TITLE):\n"
            "  1. [Core Event Split]: Frames the primary situation/context followed by ':' or ';' and the key outcome/development as an incomplete phrase.\n"
            "  2. [Actor-Driven Framing]: Centers the main person, group, or entity using elliptical attribution, comitative ('-ഉമായി'), or non-finite participial phrasing.\n"
            "  3. [Standout Detail / Hook Framing]: Leads with the most distinctive fact, figure, quote, or condition from Paragraph 1, paired with the main context via ';' or ','.\n"
            "  4. [Inverted Entry Framing]: Reverses the information order (e.g., result/reaction first and context second, or vice versa) using a distinct punctuation and clause structure.\n"
            "- FIDELITY & ANTI-CLICKBAIT RULES:\n"
            "  * Never reuse 4 or more consecutive words from the source title or first paragraph (excluding proper nouns, quoted phrases, and exact numbers).\n"
            "  * Strictly obey Rules 1–7 (zero external facts, zero acronym expansion, zero verb escalation, Arabic digits only, zero Latin script).\n"
            "  * Zero clickbait, teaser filler, exclamation marks, numbering prefixes, or HTML tags.\n\n"

            "FORMATTING REQUIREMENTS:\n"
            "- Return the article body in 'content' exclusively formatted using clean HTML tags: <p>, <b>, <i>, <ul>, <li>, <blockquote>.\n"
            "- Do not use markdown backticks (```), <h1>/<h2> tags, or tag attributes."
        )

    user_input_draft = (
        f"Source Title: {source_title}\n\n"
        f"Source Content (with HTML tags):\n{source_text}"
    )

    draft, used_model, used_key_name, used_masked = _run_stage_with_failover(
        stage_name="Stage 1",
        article_id=article_id,
        models_to_try=models_to_try,
        attempts=attempts,
        preferred_pair=None,
        system_instruction=writer_prompt,
        contents=user_input_draft,
        response_schema=RewriteResponse,
        max_output_tokens=12000,
        temperature=0.4,
        thinking_level="medium",
    )
    if not draft:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "All Gemini keys/models failed during Stage 1.",
                "attempts": attempts,
            },
        )
    # -------------------------------------------------------------
    # STAGE 2: STRICT AUDIT & CRITIC (100% Universal Invariants)
    # -------------------------------------------------------------
    audit_prompt = (
        "You are an adversarial source-fidelity auditor and quality controller.\n"
        "Your sole task is to conduct a strict factual and linguistic audit of the REWRITTEN DRAFT against the ORIGINAL SOURCE.\n"
        "Treat the ORIGINAL SOURCE as the absolute definition of truth. Do NOT fact-check against the real world.\n\n"

        "INSPECT THE DRAFT FOR ONLY THESE CRITICAL DEFECTS:\n"
        "1. EXHAUSTIVE NUMERICAL RECONCILIATION: Did the draft omit ANY discrete numerical figure present in the source, including intermediate values within multi-number statements, or write ANY number in spelled-out words instead of Arabic digits? (Every individual number appearing in the source must have a corresponding figure in the draft).\n"
        "2. LATIN SCRIPT & UNTRANSLATED LOANWORDS: Did the draft include any English words written in Latin script rather than authentic Malayalam vocabulary?\n"
        "3. DROPPED ACTORS, TITLES, OR MISATTRIBUTED AGENCY: Did the draft omit any named person, group, or official entity, drop their assigned titles, or transfer an action or statement from a named individual to an organization (or vice versa)?\n"
        "4. OUTSIDE KNOWLEDGE INJECTION: Did the draft alter, replace, or 'correct' any title, role, or claim using external real-world knowledge?\n"
        "5. UNGROUNDED EXTRAPOLATION: Did the draft invent unmentioned physical, operational, temporal, or spatial details not explicitly stated in the source?\n"
        "6. SUBSTANTIVE FACTUAL OMISSIONS: Did the draft omit, skip, or summarize away ANY concrete event, statement, explanation, temporal marker, specific classification or scope qualifier, qualifying context, or substantive factual detail present in the source text?\n\n"
        "7. ORTHOGRAPHY, TYPOGRAPHY & WORD BOUNDARIES: Did the draft contain any spelling errors, malformed character ligatures, conflicting diacritics or vowel signs, missing consonant geminations, missing whitespace between adjacent words, or non-standard transliterations?\n\n"
        "8. DRAMATIC ESCALATION & HYPERBOLE: Did the draft add unstated emotional intensifiers, sensational adjectives, or escalate the intensity of statements, disagreements, or actions beyond the plain wording of the source?\n\n"
        "9. UNAUTHORIZED ACRONYM EXPANSION: Did the draft unpack, expand, or resolve ANY acronym, abbreviation, or short-form entity into a full name that does NOT appear verbatim in the source text? Verify that every short-form acronym or abbreviation from the source still appears in its short form (or direct Malayalam phonetic transliteration) rather than being replaced by a spelled-out full name.\n\n"
        "10. HEADLINE ELLIPSIS, SCOPE & FIDELITY: Did ANY of the 4 draft titles (a) read as a grammatically complete sentence or close with a finite/copula verb instead of incomplete elliptical Malayalam headline syntax (nominal, '-ഇൽ' state, '-ഉമായി', non-finite participial, or verbless attribution), (b) include facts from paragraph 2 or later instead of strictly the opening paragraph and source title, (c) drift away from the ORIGINAL SOURCE TITLE's core focus or conflate separate claims into a distorted statement, (d) replace a key quote or specific term with a vague generic label, (e) near-duplicate another draft title, (f) violate Rules 1–9, (g) copy 4 or more consecutive non-proper-noun words from the source title or first paragraph, or (h) read as clunky bare noun-stacking or 3 disconnected telegram tags missing natural Malayalam case/participial links?\n\n"
        "11. VERBATIM COPYING & 1-TO-1 SENTENCE MIRRORING: Compare sentence progression and paragraph layout against the source. Did the draft follow the exact same sentence-by-sentence sequence as the source using only synonym swaps or verb-ending padding, mirror source '<p>' blocks 1-to-1 (for example, Draft Paragraph 2 covering the same points in the same order as Source Paragraph 2, and Draft Paragraph 3 covering the same points in the same order as Source Paragraph 3), copy any paragraph (especially Paragraph 2 onward or subheadings) nearly verbatim (excluding direct quotes and pure enumerations of proper nouns), or reuse 4 or more consecutive non-proper-noun words from the source text?\n\n"

        "DECISION CRITERIA (VERY IMPORTANT):\n"
        "- Always fill 'verification_notes' FIRST by explicitly checking every actor, acronym, number, qualifier, headline, and paragraph order before setting 'has_faults'.\n"
        "- Set has_faults=true ONLY if one of the concrete defects above is present. List exact actionable instructions under specific_faults: 'Reorder and restructure 1-to-1 mirrored paragraph: [opening words]', 'Rewrite verbatim passage: [opening words]', 'Restore missing number: [value]', 'Replace Latin script text [word] with Malayalam', 'Restore entity [name]', 'Neutralize dramatic phrasing: [word]', 'Remove sensational modifier: [word]', 'Remove unauthorized acronym expansion: [expanded name] -> use [original acronym]' etc.\n"
        "- Do NOT flag genuinely reordered sentences, active sentence structures, clause inversions, or paragraph consolidation as faults. Distinct syntax AND varied sentence progression are desired and mandatory.\n"
        "- If all facts, numbers, names, and substantive details are preserved without outside injections or Latin-script words AND every paragraph shows genuine syntactic and structural reordering, set has_faults=false and leave specific_faults empty."
    )

    user_input_audit = (
        f"--- ORIGINAL SOURCE TITLE ---\n{source_title}\n\n"
        f"--- ORIGINAL SOURCE TEXT ---\n{source_text}\n\n"
        f"--- DRAFT HEADLINES ---\n{json.dumps(draft.titles, ensure_ascii=False)}\n\n"
        f"--- DRAFT CONTENT ---\n{draft.content}"
    )

    audit, used_model, used_key_name, used_masked = _run_stage_with_failover(
        stage_name="Stage 2",
        article_id=article_id,
        models_to_try=models_to_try,
        attempts=attempts,
        preferred_pair=(used_model, used_key_name),
        system_instruction=audit_prompt,
        contents=user_input_audit,
        response_schema=AuditReport,
        max_output_tokens=8000,
        temperature=0.0,
        thinking_level="medium",
    )
    if not audit:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Stage 1 succeeded, but all Gemini keys/models failed during Stage 2.",
                "attempts": attempts,
            },
        )
    # -------------------------------------------------------------
    # STAGE 3: FACTUAL CORRECTION PATCH (100% Universal Invariants)
    # -------------------------------------------------------------
    if audit.has_faults and audit.specific_faults:
        logger.info(f"Article {article_id}: Stage 3 - Auditor flagged discrepancies ({audit.specific_faults}). Applying patch...")

        patch_prompt = (
            "You are a Senior Newsdesk Editor.\n"
            "Your task is to apply a surgical correction patch to the 'Initial Draft' to fix ONLY the specific issues flagged by the auditor.\n\n"

            "CRITICAL CORRECTION RULES (NO UNDO LOOP):\n"
            "1. PRESERVE THE REWRITTEN SYNTAX: The 'Initial Draft' is your primary narrative baseline. "
            "Do NOT revert sentences, vocabulary, or clause structures back to the original source text.\n"
            "2. SURGICAL REPAIR ONLY: Fix only the exact faults listed in 'Auditor Flags' (e.g. for any passage flagged as 1-to-1 mirrored or verbatim/copied, use 'paragraph_plan' to genuinely regroup paragraphs, reorder sentences/facts, and invert clause structures while keeping 100% of its facts—unless it is strictly an enumeration of proper nouns or a direct quote; restore an omitted quantitative value in Arabic digits or dropped qualifier; replace Latin-script English text with authentic Malayalam vocabulary; restore an omitted entity name/title; correct corrupted character combinations/typos; or excise an ungrounded detail).\n"
            "3. NO LOSS OF REWRITTEN QUALITY: Keep the fresh, active journalistic Malayalam prose intact while making the text 100% factually compliant.\n"
            "4. HEADLINES: Ensure all 4 titles use grammatically INCOMPLETE Malayalam newsdesk syntax (clipped elliptical segments joined by ':', ';', or ',' without closing finite/copula verbs), remain structurally distinct, preserve key specific terms/quotes, stay anchored to the 'Original Source Title', and draw facts strictly from ONLY the opening first paragraph."
        )

        user_input_patch = (
            f"Auditor Flags to Fix:\n"
            f"{chr(10).join('- ' + f for f in audit.specific_faults)}\n\n"
            f"Original Source Title:\n{source_title}\n\n"
            f"Draft Headlines for Reference:\n{json.dumps(draft.titles, ensure_ascii=False)}\n\n"
            f"Initial Draft (PRIMARY BASELINE TO PRESERVE AND PATCH):\n{draft.content}\n\n"
            f"Original Source Content (FOR FACT-CHECKING REFERENCE ONLY):\n{source_text}"
        )

        final_draft, used_model, used_key_name, used_masked = _run_stage_with_failover(
            stage_name="Stage 3",
            article_id=article_id,
            models_to_try=models_to_try,
            attempts=attempts,
            preferred_pair=(used_model, used_key_name),
            system_instruction=patch_prompt,
            contents=user_input_patch,
            response_schema=RewriteResponse,
            max_output_tokens=12000,
            temperature=0.25,
            thinking_level="medium",
        )
        if not final_draft:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Audit flagged faults, but all Gemini keys/models failed during Stage 3.",
                    "attempts": attempts,
                },
            )
        logger.info(f"Article {article_id}: Stage 3 - Successfully applied surgical corrections.")
    else:
        logger.info(f"Article {article_id}: Stage 2 - Draft passed audit with zero defects. Finalizing.")
        final_draft = draft

    result = verify_and_clean_output(final_draft)
    result["key_used"] = f"{used_masked} · {used_model}"
    result["attempts"] = attempts
    return result


# ==========================================
# 4. Failover Engine & API Runner
# ==========================================

def _mask_key(key_name: str, api_key: str) -> str:
    suffix = api_key[-4:] if len(api_key) >= 4 else "****"
    return f"{key_name} (...{suffix})"


def _summarize_gemini_error(safe_err: str) -> tuple[str, str]:
    """Maps verbose Gemini/SDK exceptions to a short code and human-readable reason."""
    lower = safe_err.lower()

    if "504" in lower or "deadline_exceeded" in lower or "deadline expired" in lower:
        return "504", "Deadline exceeded"
    if "503" in lower or "unavailable" in lower or "high demand" in lower:
        return "503", "High demand"
    if "429" in lower or "resource_exhausted" in lower or "quota" in lower:
        return "429", "Quota / rate limit"
    if "403" in lower or "permission_denied" in lower:
        if "free tier" in lower:
            return "403", "Free tier unavailable"
        return "403", "Permission denied"
    if "404" in lower or "not_found" in lower:
        return "404", "Model not found"
    if "timed out" in lower or "timeout" in lower:
        return "TIMEOUT", "Timed out"
    if "400" in lower or "invalid_argument" in lower:
        return "400", "Invalid request"

    first_line = safe_err.splitlines()[0].strip() if safe_err else "Unknown error"
    return "ERR", first_line[:60]


def _build_client(api_key: str) -> genai.Client:
    http_kwargs = {"timeout": PER_CALL_TIMEOUT_MS}
    # Disable the SDK's hidden multi-retry backoff so failover stays fast
    if hasattr(types, "HttpRetryOptions"):
        http_kwargs["retry_options"] = types.HttpRetryOptions(attempts=1)
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(**http_kwargs),
    )


def _run_stage_with_failover(
    stage_name: str,
    article_id: int,
    models_to_try: list[str],
    attempts: list[dict],
    preferred_pair: tuple[str, str] | None,
    system_instruction: str,
    contents: str,
    response_schema,
    max_output_tokens: int,
    temperature: float,
    thinking_level: str,
):
    """Runs a single pipeline stage across (model, key) pairs, preserving prior stages."""
    ordered_models = list(models_to_try)
    if preferred_pair and preferred_pair[0] in ordered_models:
        ordered_models.sort(key=lambda m: 0 if m == preferred_pair[0] else 1)

    for model_name in ordered_models:
        ordered_keys = list(GEMINI_KEYS)
        if preferred_pair and preferred_pair[0] == model_name:
            ordered_keys.sort(key=lambda item: 0 if item[0] == preferred_pair[1] else 1)
        elif ordered_keys:
            offset = article_id % len(ordered_keys)
            ordered_keys = ordered_keys[offset:] + ordered_keys[:offset]

        saw_503_for_model = False
        transient_failures = 0

        for key_name, api_key in ordered_keys:
            masked = _mask_key(key_name, api_key)
            logger.info(f"Article {article_id}: {stage_name} - Trying {masked} ({model_name})")

            try:
                client = _build_client(api_key)
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=_make_generation_config(
                        system_instruction=system_instruction,
                        response_schema=response_schema,
                        max_output_tokens=max_output_tokens,
                        temperature=temperature,
                        thinking_level=thinking_level,
                        model_name=model_name,
                    ),
                )
                if resp.parsed:
                    parsed = resp.parsed
                elif resp.text:
                    parsed = response_schema(**json.loads(resp.text))
                else:
                    raise ValueError("Empty response from Gemini.")

                return parsed, model_name, key_name, masked

            except Exception as e:
                safe_err = str(e).replace(api_key, f"...{api_key[-4:]}")
                err_code, err_reason = _summarize_gemini_error(safe_err)
                attempts.append({
                    "key": masked,
                    "model": model_name,
                    "code": err_code,
                    "reason": err_reason,
                })
                logger.warning(f"Gemini {masked} ({model_name}) failed on article {article_id} ({stage_name}): {safe_err}")

                if err_code == "503":
                    saw_503_for_model = True

                # 503/504/TIMEOUT are model/server issues: move to next model after cap.
                # Keep rotating all keys on 429 (per-project quota).
                if err_code in ("503", "504", "TIMEOUT"):
                    transient_failures += 1
                    if transient_failures >= MAX_TRANSIENT_ERRORS_PER_MODEL:
                        logger.warning(
                            f"Article {article_id}: {model_name} hit {transient_failures} "
                            f"transient errors on {stage_name}; moving to next model."
                        )
                        break
                continue

        if saw_503_for_model:
            logger.warning(f"Article {article_id}: {model_name} hit 503 unavailability on {stage_name}; trying fallback model if configured.")

    return None, None, None, None


def call_gemini_with_failover(source_title: str, source_text: str, article_id: int) -> dict:
    """Executes Stage 1 -> Stage 2 -> Stage 3 with per-stage failover."""
    if not GEMINI_KEYS:
        raise HTTPException(status_code=500, detail="No Gemini API keys configured.")

    models_to_try = [GEMINI_MODEL]
    for fallback_model in GEMINI_FALLBACK_MODELS:
        if fallback_model not in models_to_try:
            models_to_try.append(fallback_model)

    attempts = []
    result = execute_audit_and_correction_pipeline(
        source_title=source_title,
        source_text=source_text,
        article_id=article_id,
        models_to_try=models_to_try,
        attempts=attempts,
    )
    logger.info(f"Finished rewrite for article {article_id} using {result['key_used']}")
    return result


# ==========================================
# 5. FastAPI Endpoint
# ==========================================

def _run_rewrite_job(article_id: int, raw_title: str, raw_content: str):
    try:
        cleaned_content = clean_html_noise(raw_content)
        result = call_gemini_with_failover(
            source_title=raw_title,
            source_text=cleaned_content,
            article_id=article_id,
        )
        with _in_flight_lock:
            _rewrite_jobs[article_id] = {
                "status": "completed",
                "article_id": article_id,
                "key_used": result.get("key_used"),
                "attempts": result.get("attempts", []),
                "titles": result["titles"],
                "content": result["content"],
                "finished_at": time.time(),
            }
    except HTTPException as he:
        detail = he.detail if isinstance(he.detail, dict) else {"message": str(he.detail), "attempts": []}
        with _in_flight_lock:
            _rewrite_jobs[article_id] = {
                "status": "failed",
                "article_id": article_id,
                "message": detail.get("message", "The rewrite request failed."),
                "attempts": detail.get("attempts", []),
                "finished_at": time.time(),
            }
    except Exception as e:
        logger.exception(f"Unexpected rewrite failure for article {article_id}")
        with _in_flight_lock:
            _rewrite_jobs[article_id] = {
                "status": "failed",
                "article_id": article_id,
                "message": str(e),
                "attempts": [],
                "finished_at": time.time(),
            }
    finally:
        with _in_flight_lock:
            _in_flight_articles.discard(article_id)


@router.post("/admin/rewrite/{article_id}")
def rewrite_article(article_id: int, admin=Depends(verify_admin)):
    with _in_flight_lock:
        if article_id in _in_flight_articles:
            return {
                "success": True,
                "status": "processing",
                "article_id": article_id,
            }

    db = SessionLocal()
    try:
        article = db.query(Article).filter(Article.id == article_id).first()
        if not article:
            raise HTTPException(status_code=404, detail="Article not found.")
        if article.status != "pending":
            raise HTTPException(
                status_code=400,
                detail="Only pending articles can be rewritten.",
            )

        raw_title = article.title
        raw_content = article.content
    finally:
        db.close()

    with _in_flight_lock:
        if article_id in _in_flight_articles:
            return {
                "success": True,
                "status": "processing",
                "article_id": article_id,
            }
        _in_flight_articles.add(article_id)
        _rewrite_jobs[article_id] = {
            "status": "processing",
            "article_id": article_id,
            "started_at": time.time(),
        }

    threading.Thread(
        target=_run_rewrite_job,
        args=(article_id, raw_title, raw_content),
        daemon=True,
    ).start()

    return {
        "success": True,
        "status": "processing",
        "article_id": article_id,
    }


@router.get("/admin/rewrite/status/{article_id}")
def rewrite_status(article_id: int, admin=Depends(verify_admin)):
    with _in_flight_lock:
        job = _rewrite_jobs.get(article_id)

    if not job:
        raise HTTPException(status_code=404, detail="No rewrite job found for this article.")

    return job