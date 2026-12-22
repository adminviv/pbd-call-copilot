"""The suggestion engine: transcript window -> topic -> papers -> 'ask next' cards.

Three Claude calls per window:
  1. read the latest stretch of conversation, name the topic, and pick search terms
  2. given only the retrieved papers, write up to 2 cards - or none
  3. claim check: each card's factual claims must be backed by its cited passage
     or by what was said on the call; unsupported cards are dropped

Claude may only cite papers it was handed; every citation is also checked
against NCBI (verify.py) and dropped if it doesn't resolve.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, List

import anthropic

import knowledge
import orgkb
import verify

MODEL = "claude-opus-5"

# Private settings live outside the code, so the app can be shared without them:
#   ~/.pbd.env                      ANTHROPIC_API_KEY, ANTHROPIC_WORKSPACE_ID (one key for all PBD tools)
#   ~/.pbd-copilot/profile.md       who the CEO is, family context, PBD's topics of interest
SHARED_ENV = Path.home() / ".pbd.env"
DEFAULT_WORKSPACE = "wrkspc_01LfRGG3Ds73MxAPdchpbcgi"   # PBD workspace (an ID, not a secret)
PROFILE = Path(os.environ.get("COPILOT_PROFILE", Path.home() / ".pbd-copilot" / "profile.md"))


def _load_shared_env() -> None:
    """ANTHROPIC_API_KEY and ANTHROPIC_WORKSPACE_ID from ~/.pbd.env (env vars win)."""
    if not SHARED_ENV.exists():
        return
    for line in SHARED_ENV.read_text(encoding="utf-8", errors="replace").splitlines():
        key, _, value = line.partition("=")
        if key in ("ANTHROPIC_API_KEY", "ANTHROPIC_WORKSPACE_ID") and value.strip():
            os.environ.setdefault(key, value.strip())


_client = None


def get_client() -> "anthropic.Anthropic":
    """Created on first use, so the app can start (and ask for the key) before one exists."""
    global _client
    if _client is None:
        _load_shared_env()
        # The research@pbdproject.org key is not workspace-scoped, so every request names the workspace.
        _client = anthropic.Anthropic(
            default_headers={"anthropic-workspace-id": os.environ.get("ANTHROPIC_WORKSPACE_ID", DEFAULT_WORKSPACE)}
        )
    return _client


def has_key() -> bool:
    _load_shared_env()
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def save_key(key: str) -> str:
    """Check the key with a free call, then store it in ~/.pbd.env. Returns an error message or ''."""
    global _client
    if not key.startswith("sk-ant-"):
        return "That doesn't look like a PBD key. It starts with sk-ant-"
    try:
        anthropic.Anthropic(api_key=key, default_headers={
            "anthropic-workspace-id": os.environ.get("ANTHROPIC_WORKSPACE_ID", DEFAULT_WORKSPACE)}).models.list(limit=1)
    except anthropic.AuthenticationError:
        return "That key was not accepted. Check it was copied in full."
    except Exception as e:  # offline etc. - still save, the call itself will retry
        print("key check skipped:", e)
    lines = [l for l in (SHARED_ENV.read_text(encoding="utf-8", errors="replace").splitlines() if SHARED_ENV.exists() else [])
             if not l.startswith("ANTHROPIC_API_KEY=")]
    SHARED_ENV.write_text("\n".join(lines + [f"ANTHROPIC_API_KEY={key}"]) + "\n", encoding="utf-8")
    os.environ["ANTHROPIC_API_KEY"] = key
    _client = None
    return ""


def private_profile() -> str:
    return PROFILE.read_text(encoding="utf-8", errors="replace") if PROFILE.exists() else ""


CONTEXT = """You support the CEO of PBD Project during live calls with researchers, funders, partners and
board members. On these calls he
speaks on behalf of PBD Project - he is not just asking science questions, he is representing the
organization.

PBD Project is a nonprofit research accelerator and biotech incubator for peroxisome science
("Incubating breakthroughs in peroxisome science"). Its three pillars:
- Cultivate ecosystems: bring researchers into PBD's network, connect labs that should work
  together, link patient communities with researchers.
- Unlock capital: fund labs directly, co-apply for or support grants (support letters), point
  researchers to funding.
- Incubate solutions: shared tools, assays, models and data, drug repurposing, turning findings into
  therapies.

He is NOT a scientist. Write everything he reads at a college-graduate level, not a scientist level:
everyday words, short sentences. When a technical term can't be avoided, explain it in the card's
'terms' list (e.g. "hexamer = a ring made of six copies of a protein").

What he wants most (his words: "The person said these things. What does that mean for us? What are
good clarifying questions to ask in topics we're interested in?"):
1. The implication for PBD of what the researcher just said, and a question to clarify it,
   pressure-test it, or find the next step (e.g. "have they tested this in an area we care about?").
2. A plain-language version of what the researcher just said, when they got technical - not a
   dictionary definition, but what they mean (e.g. "the PEX19 hexamer oxidizes X" -> "the protein
   PEX19 breaks down X").

The transcript comes from automatic transcription and garbles science terms (e.g. "series 48" =
CDC48, "PAX5" = PEX5, "P 97" = p97) and people's names. Always write names and terms in their
correct form.

Hard rules for anything he might say out loud:
- Never commit PBD Project's money, staff, strains, cell lines, data or other resources, and never
  claim PBD has something it may not have. Offer to explore instead ("Would a small pilot be useful?",
  "Would patient cell lines help?"). He decides what to commit.
- Never mention his family in the words he would say.
- Don't make him assert statistics or findings as fact unless the cited passage states them.

Private briefing (names, family context, PBD's topics of interest):
""" + private_profile() + ("""

PBD knowledge base (background about PBD, its people and a plain-words glossary). Use it to judge
what something means for PBD and to explain terms the same way PBD does. Anything listed as
UNCONFIRMED or under "Not yet confirmed" is uncertain: never put it in words Andrew would say.
""" + orgkb.base() if orgkb.base() else "")

# running cost tally (claude-opus-5: $5 / $25 per million input / output tokens)
USAGE = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
PRICE_IN, PRICE_OUT = 5.0, 25.0


def cost_so_far() -> float:
    return (USAGE["input_tokens"] * PRICE_IN + USAGE["output_tokens"] * PRICE_OUT) / 1e6


def _call(system: str, user: str, schema: dict, effort: str) -> dict:
    resp = get_client().messages.create(
        model=MODEL,
        max_tokens=4000,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user}],
        thinking={"type": "adaptive"},
        extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
        extra_body={
            "fallbacks": "default",
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        },
    )
    USAGE["calls"] += 1
    USAGE["input_tokens"] += resp.usage.input_tokens
    USAGE["output_tokens"] += resp.usage.output_tokens
    if resp.stop_reason == "refusal":
        return {}
    text = "".join(b.text for b in resp.content if b.type == "text")
    return json.loads(text)


TOPIC_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["topic", "in_plain_words", "search_terms", "worth_suggesting"],
    "properties": {
        "topic": {"type": "string"},
        "in_plain_words": {"type": "string"},
        "search_terms": {"type": "array", "items": {"type": "string"}},
        "worth_suggesting": {"type": "boolean"},
    },
}

CARDS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["cards"],
    "properties": {
        "cards": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "ask", "why", "terms", "pmcid", "connection"],
                "properties": {
                    "kind": {"type": "string", "enum": ["science", "next_step"]},
                    "ask": {"type": "string"},
                    "why": {"type": "string"},
                    "terms": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["term", "plain"],
                            "properties": {"term": {"type": "string"}, "plain": {"type": "string"}},
                        },
                    },
                    "pmcid": {"type": "string"},
                    "connection": {"type": "string"},
                },
            },
        }
    },
}


def find_topic(window_text: str, recent_text: str, meeting: str = "") -> dict:
    return _call(
        CONTEXT,
        (f"About this meeting (from the calendar):\n{meeting}\n" if meeting else "") +
        "Earlier in the call (for context only):\n" + recent_text[-6000:] +
        "\n\nLatest stretch of the call:\n" + window_text +
        "\n\nName the topic of the latest stretch in under 12 words (plain words). In 'in_plain_words', "
        "restate what was MEANT in the latest stretch in 1-2 short sentences a college graduate would "
        "follow - usually the researcher's point; if Andrew did most of the talking, his. Paraphrase only: "
        "copy any number exactly as said with its meaning unchanged ('15% less active' must not become "
        "'15% as active'), and never add names, facts or background that were not said. If several "
        "people spoke, say 'they' rather than guessing who said what. Never mention the CEO's family, "
        "or anyone's children or personal medical history - summarise the science or the plan instead. "
        "Leave it empty only for small talk. Then give 3-6 "
        "short literature search terms (1-3 words each, e.g. 'Cdc48 Ubx2', 'pexophagy') using correct scientific terms (fix transcription errors; "
        "prefer distinctive terms like protein names over generic words). Set worth_suggesting "
        "to false only for small talk, greetings, or scheduling. Funding, collaboration and career-plan "
        "talk IS worth suggesting on - that's where PBD Project's next steps come from.",
        TOPIC_SCHEMA,
        effort="low",
    )


def write_cards(window_text: str, topic: str, papers: List[Dict], already_shown: List[str],
                meeting: str = "") -> List[Dict]:
    sources = "\n\n".join(
        f"[{p['pmcid']}] {p['title']} ({p.get('source')})\n{p['text']}" for p in papers
    )
    return _call(
        CONTEXT,
        (f"About this meeting (from the calendar):\n{meeting}\n" if meeting else "") +
        f"Current topic: {topic}\n\nLatest stretch of the call:\n{window_text}\n\n"
        f"Papers available (cite ONLY these, by the ID in brackets):\n{sources}\n\n"
        f"Questions already shown to Andrew: {json.dumps(already_shown)}\n"
        "Don't repeat any of them, and don't repeat the same idea or offer in new words. If the only "
        "good next step was already shown, return a science card or nothing.\n\n"
        "Write 0-2 suggestions for what Andrew, speaking for PBD Project, could say or ask next. "
        "Andrew glances at them mid-conversation, so each 'ask' is at most 30 words, in everyday words "
        "he can say out loud with confidence (college-graduate level, no scientist jargon), and specific "
        "to what the researcher just said. Prefer questions that clarify, pressure-test, or find the next "
        "step on a topic PBD cares about. Two kinds:\n"
        "- kind 'science': a question that clarifies or pressure-tests what the researcher said in light "
        "of PBD's topics. Must be backed by one of the papers above (set pmcid). Write one ONLY when the "
        "latest stretch is about biology or medicine AND the paper shares a specific gene, protein, assay, "
        "disease or organism with what was just said. If the talk is about services, workforce, equity, "
        "process, funding, people or logistics, write no science card - even when a disease is mentioned. "
        "Keep the question within the listener's own field, as shown by what they said (a program officer "
        "funds research; don't ask them about their own experiments).\n"
        "- kind 'next_step': a concrete move for PBD Project, phrased as a proposal or question, never a "
        "commitment - float a pilot experiment, ask whether PBD resources (patient cell lines, models, "
        "PeroxiOS, a support letter, funding) would help, ask what the researcher would need, or suggest "
        "an introduction. Grounded in the call itself; set pmcid to "
        "an empty string unless a paper above directly supports it.\n"
        "'why' answers 'what does this mean for PBD?' in one plain sentence (at most 25 words): the "
        "implication of what the researcher said for the topics PBD cares about. "
        "'terms': every technical word left in 'ask' or 'why', each explained in at most 12 everyday "
        "words (an analogy is fine); empty list if there are none. "
        "'connection' names a person or lab worth connecting ONLY if that name appears verbatim in the "
        "call transcript or the paper text above; otherwise leave it empty. "
        "Base every card on what was actually said in the latest stretch: never say 'your X' or 'you said' "
        "about anything not in the transcript, and never present PBD background as something the "
        "researcher said. Use a number only if it appears in the transcript or the cited paper, and then "
        "say what it measured and what it is compared with, and only if the paper is about the same disease "
        "or field as your point; never use a patient-outcome number to argue about a lab assay, and never "
        "describe durations, amounts or plans that nobody stated. Asking what something would take is fine, "
        "but never imply PBD will pay or 'see what's possible' with money. "
        "Never invent facts about PBD Project beyond the context given. If nothing genuinely useful "
        "fits, return no cards - silence beats a weak "
        "or generic suggestion.",
        CARDS_SCHEMA,
        effort="medium",
    ).get("cards", [])


CHECK_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdicts"],
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["index", "supported", "problem"],
                "properties": {
                    "index": {"type": "integer"},
                    "supported": {"type": "boolean"},
                    "problem": {"type": "string"},
                },
            },
        }
    },
}


def check_claims(window_text: str, cards: List[Dict], by_id: Dict[str, Dict], notes: str = "") -> List[Dict]:
    """Second opinion on each card: are its factual claims backed, and does it follow the rules?"""
    if not cards:
        return []
    blocks = []
    for i, c in enumerate(cards):
        paper = by_id.get(c["pmcid"]) if c["pmcid"] else None
        passage = f"[{c['pmcid']}] {paper['title']}\n{paper['text']}" if paper else "(no paper cited)"
        blocks.append(f"CARD {i}\nkind: {c['kind']}\nask: {c['ask']}\nwhy: {c['why']}\n"
                      f"terms: {json.dumps(c.get('terms', []))}\n"
                      f"connection: {c['connection']}\ncited passage:\n{passage}")
    verdicts = _call(
        CONTEXT,
        (f"PBD's notes on people in this call (count as a source):\n{notes}\n\n" if notes else "") +
        f"Call transcript (latest stretch):\n{window_text}\n\n" + "\n\n".join(blocks) +
        "\n\nYou are the fact-checker. For each card, mark supported=false if ANY of these hold: a "
        "factual claim in 'ask' or 'why' is not stated in its cited passage, PBD's notes or knowledge base, "
        "and was not said on the call; a claim relies on something marked UNCONFIRMED; "
        "the cited passage is about something else; the 'ask' commits PBD money or resources or claims "
        "PBD has something; the 'ask' mentions the CEO's family; a 'connection' names someone "
        "not in the transcript or passage; the 'ask' uses scientist jargon a college graduate wouldn't "
        "know without explaining it in 'terms'; a number in 'ask' or 'why' is not in the passage or "
        "transcript, or is quoted without what it measured; the card attributes to the researcher "
        "something they did not say; a science card's paper shares no specific gene, protein, assay, "
        "disease or organism with the transcript, or the topic is services, workforce, equity or funding "
        "rather than biology; a number comes from a paper about a different disease or field; the card "
        "implies PBD will pay or fund something. General background any scientist would know is fine. Put the "
        "reason in 'problem' (empty string if supported).",
        CHECK_SCHEMA,
        effort="medium",
    ).get("verdicts", [])
    return verdicts


_NUMBER = re.compile(r"(?<![A-Za-z0-9.:\-])\d+(?:\.\d+)?(?![A-Za-z0-9])")


def _unsourced_numbers(text: str, sources: str) -> List[str]:
    """Numbers in `text` (10+, decimals, or with %) that appear nowhere in `sources`.
    Gene and protein names like PEX5, p97 or C26:0 are not counted as numbers."""
    found = {round(float(f)) for f in _NUMBER.findall(sources)}   # "about 48%" may round 48.4%
    out = []
    for m in _NUMBER.finditer(text):
        n = m.group(0)
        small_whole = "." not in n and int(n) < 10 and not text[m.end():m.end() + 1] == "%"
        if not small_whole and round(float(n)) not in found:
            out.append(n)
    return out


def suggest(window_text: str, recent_text: str, already_shown: List[str], meeting: str = "") -> Dict:
    notes = orgkb.for_call(meeting, recent_text[-6000:] + "\n" + window_text)
    if notes:   # what PBD knows about the people in this meeting / named so far
        meeting = (meeting + "\n" if meeting else "") + "PBD's notes on people and organizations in this call:\n" + notes
    topic = find_topic(window_text, recent_text, meeting)
    plain = topic.get("in_plain_words", "")
    if _unsourced_numbers(plain, window_text + "\n" + recent_text):
        plain = ""   # a summary that changed a number is worse than none; the topic still shows
    result = {"topic": topic.get("topic"), "in_plain_words": plain, "search_terms": topic.get("search_terms", []), "cards": [], "dropped": []}
    if not topic.get("worth_suggesting"):
        return result
    papers = knowledge.search_all(topic.get("search_terms", []))
    result["papers_found"] = len(papers)
    by_id = {p["pmcid"]: p for p in papers}
    drafted = write_cards(window_text, topic["topic"], papers, already_shown, meeting)
    failed = {v["index"]: v["problem"] for v in check_claims(window_text, drafted, by_id, notes) if not v["supported"]}
    for i, card in enumerate(drafted):
        if i in failed:
            result["dropped"].append({"card": card, "reason": "claim check: " + failed[i]})
            continue
        cited = by_id.get(card["pmcid"], {}).get("text", "") if card["pmcid"] else ""
        stray = _unsourced_numbers(card["ask"] + " " + card["why"], window_text + "\n" + cited + "\n" + notes)
        if stray:
            result["dropped"].append({"card": card, "reason": "number not in call or paper: " + ", ".join(stray)})
            continue
        if not card["pmcid"]:
            if card["kind"] == "next_step":
                card["paper"] = None
                result["cards"].append(card)
            else:
                result["dropped"].append({"card": card, "reason": "science card without a paper"})
            continue
        paper = by_id.get(card["pmcid"])
        rec = verify.verify(card["pmcid"], paper["title"]) if paper else None
        if not rec:
            result["dropped"].append({"card": card, "reason": "citation did not verify"})
            continue
        card["paper"] = {"title": rec["title"], "journal": rec["journal"], "year": rec["year"],
                         "first_author": rec["first_author"], "pmid": rec["pmid"],
                         "found_in": paper.get("source")}
        result["cards"].append(card)
    return result
