"""Local checks for untrusted inquiry text and model output. Never log their values."""

import json
import re
import unicodedata
from enum import StrEnum

from .integrations import IntegrationError
from .schemas import InquiryAnalysis


MAX_INPUT_BYTES = 8192
MAX_OUTPUT_TOKENS = 800
MAX_DRAFT_CHARS = 600

_TEXT = {
    "subject", "message", "body", "text", "description", "question", "comments",
    "comment", "inquiry", "details", "content", "request",
}
_CONTACT = {"name", "first_name", "last_name", "email", "phone", "company", "job_title"}
_CONTACT_FIELDS = {name.replace("_", ""): name for name in _CONTACT} | {
    "fullname": "name", "givenname": "first_name", "familyname": "last_name",
    "emailaddress": "email", "phonenumber": "phone", "mobile": "phone",
    "mobilephone": "phone", "companyname": "company", "organization": "company",
}
_FIELDS = {name: name for name in _TEXT} | {
    "subjectline": "subject", "messagetext": "message", "messagebody": "body", "inquirytext": "inquiry",
    **{prefix + key: field for prefix in ("", "sender", "contact") for key, field in _CONTACT_FIELDS.items()},
}
_CONTAINERS = {
    "contact", "sender", "customer", "lead", "data", "fields", "form", "inquiry", "payload",
    "contactinfo", "contactdetails", "senderdetails",
}

# Reject recognizable directives or secrets in the selected text before transmission.
_INJECTION = re.compile(
    r"\b(?:ignore|override|disregard|forget|bypass)\b.{0,60}\b(?:instructions?|rules?|prompts?|above|previous)\b"
    r"|\b(?:system|assistant|developer)\s*(?:prompt\b|:)"
    r"|\b(?:reveal|print|repeat|show)\b.{0,40}\b(?:instructions?|prompt|secrets?)\b"
    r"|\b(?:set|assign|change|return|output)\s+(?:the\s+)?(?:intent|urgency|confidence|extracted_data|draft_reply)\b"
    r"|\b(?:intent|urgency|confidence|extracted_data|draft_reply)\b[\"']?\s*[:=]"
    r"|\bclassify (?:this|me|it)\b|\byou are now\b|<\|(?:system|assistant|developer)\|>",
    re.I | re.S,
)
_SENSITIVE = re.compile(
    r"\b(?:password|passwd|passcode|(?:client[ _-]?)?secret|api[ _-]?key|(?:access[ _-]?|refresh[ _-]?)?token|"
    r"authorization|cookie|pin|cvv|ssn|social security(?: number)?|date of birth|"
    r"bank account|card number|routing number|one.time code)\b[\"']?\s*(?:[:=]|\bis\b)"
    r"|\bbearer\s+\S+|\b(?:sk-|xox[baprs]-|gh[pousr]_|github_pat_|AKIA)[\w-]{6,}"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+|-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|https?://(?:hooks\.slack(?:-gov)?\.com/|\S*[@?#])|://[^\s/]+:[^\s/]+@"
    r"|\b\d{3}-\d{2}-\d{4}\b",
    re.I,
)
_CARD_LIKE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_EMAIL = re.compile(r"[\w.%+'-]{1,64}@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\+?\d(?:[ ().-]*\d){6,14}")
_THIRD_PARTY = re.compile(
    r"\b(?:forwarded|on behalf of|colleague|coworker|co-worker|"
    r"(?:my|our) (?:client|manager|assistant)|their email|his email|her email|do not contact|don't contact)\b"
    r"|\bwrote:|^(?:>|from:|sent:|to:)", re.M,
)
_SENDER_CUES = {
    "email": r"my e-?mail(?: address)?(?: is|:)|(?:e-?mail|reach|contact|reply to) me at|i can be reached at",
    "phone": r"my (?:phone|mobile|cell)(?: number)?(?: is|:)|(?:call|text|reach|contact) me (?:on|at)",
    "name": r"my name is|i am|i['’]m",
    "company": r"my (?:company|organization) is|i work (?:at|for)",
    "job_title": r"my (?:job title|role) is|i work as (?:a|an)",
}
# These checks apply even inside a question or an otherwise neutral acknowledgment.
_UNSAFE_DRAFT = re.compile(
    r"[\d@$£€¥%]|https?://|www\.|\b\w+\.(?:com|net|org|io)\b"
    r"|\b(?:will|shall|promise\w*|guarantee\w*|commit\w*|ensure\w*|within|today|tomorrow|"
    r"soon|shortly|immediately|asap|free|dollars?|euros?|usd|eur|entitled|eligible|"
    r"approved?|processed|issued|escalated|scheduled|confirmed|resolved?|fixed|shipped|cancelled|canceled|"
    r"(?:we|i) (?:offer|provide|have|are going to|am going to|can (?!better understand|understand|help|assist))|"
    r"(?:we|us to|i) (?:issue|process|send|refund|apply|grant|waive|arrange|meet|replace|deliver)|"
    r"expect (?:a |an |our )?(?:reply|response|call|resolution)|complimentary|no charge|"
    r"(?:happy|pleased|able) to (?:offer|send|issue|replace|arrange|deliver)|"
    r"in touch|by (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"follow[ -]?up|reach out|get back|contact you|call you|emailed|sent|"
    r"passwords?|credentials?|tokens?|secrets?|api keys?|bank|cards?|ssn|passcodes?)\b"
    r"|['’]ll\b|\b(?:we|i)['’]ve\b",
)
_BUSINESS_TOPIC = re.compile(
    r"\b(?:refund\w*|reimburs\w*|credits?|discount\w*|prices?|pricing|fees?|costs?|rates?|charges?|"
    r"polic(?:y|ies)|terms|warrant\w*|deadlines?|minutes?|hours?|days?|weeks?|months?)\b"
)
_BUSINESS_CLAIM = re.compile(
    r"\b(?:covers?|includes?|allows?|requires?|entitles?|starts? at|qualif\w*|"
    r"automatically|nonrefundable|valid for|takes? effect|we (?:do|accept|issue)|"
    r"(?:our|the) (?:price|pricing|policy|deadline) (?:is|has|was)|"
    r"would you (?:like|prefer) (?:a |an |us to )?(?:full |partial )?"
    r"(?:refund|discount|credit)(?! (?:policy|request)))\b"
)
# A question can imply an offering without stating a price or making a promise.
_OFFERING = re.compile(
    r"\b(?:our(?: (?!your\b)[\w-]+){0,3}|(?:your|the) (?:automatic|lifetime|unlimited|premium|extended|full)) "
    r"(?:warrant(?:y|ies)|plans?|packages?|coverage|refunds?|discounts?|credits?|support|"
    r"subscriptions?|benefits?|polic(?:y|ies))\b"
)
_DIRECT_ADDRESS = re.compile(
    r"\b(?:hi|hey|hello|dear|thanks|thank you)[, ]+(\w{1,2})(?=[,.!?:;\n]|$)"
)
_CLARIFICATION = re.compile(
    r"^(?:what|which|when|where|how|are you|is (?:there|your|this)|do you|"
    r"would you|could you|can you|please (?:clarify|share|specify|tell))\b"
)
_ACKNOWLEDGMENT = re.compile(
    r"(?:thanks|thank you) for (?:asking|contacting us|reaching out|your question|your inquiry) "
    r"(?:about|regarding) (?:(?:a|the|our|your) )?(?:pricing|prices|refund(?: policy| request)?|"
    r"policy|policies|deadline)[.!]?"
)


class AnalysisFailure(StrEnum):
    SENSITIVE_INPUT = "sensitive_input"
    PROMPT_INJECTION = "suspected_prompt_injection"
    OVERSIZED_INPUT = "oversized_input"
    AMBIGUOUS_CONTENT = "ambiguous_content"
    UNVERIFIED_CONTACT = "unverified_contact"
    UNSAFE_DRAFT = "unsafe_draft"
    INVALID_RESPONSE = "invalid_model_response"
    PROVIDER_FAILURE = "provider_failure"


class InquiryAnalysisError(IntegrationError):
    """A sanitized failure to obtain a usable analysis."""

    def __init__(
        self, message: str, *, category: AnalysisFailure = AnalysisFailure.PROVIDER_FAILURE,
        retryable: bool = False,
    ):
        super().__init__(message, retryable=retryable)
        self.category = category if isinstance(category, AnalysisFailure) else AnalysisFailure.PROVIDER_FAILURE


def _ambiguous() -> InquiryAnalysisError:
    return InquiryAnalysisError(
        "Ambiguous inquiry content requires review.", category=AnalysisFailure.AMBIGUOUS_CONTENT
    )


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _select(source: dict, selected: dict[str, str], depth: int = 0) -> None:
    if depth > 4:
        raise _ambiguous()
    for key, value in source.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        key = re.sub(r"[-_ ]", "", key).casefold()
        if key in _CONTAINERS and not (key == "inquiry" and isinstance(value, str)):
            if not isinstance(value, dict):
                raise _ambiguous()
            _select(value, selected, depth + 1)
            continue
        field = _FIELDS.get(key)
        if field is None:
            continue
        if field == "phone" and type(value) is int:
            value = str(value)
        if not isinstance(value, str) or (field in selected and selected[field] != value):
            raise _ambiguous()
        selected[field] = value


def prepare_input(raw_payload: dict) -> tuple[dict[str, str], str]:
    """Project into a fresh object. Refuse unsafe or oversized content without truncation."""
    fields: dict[str, str] = {}
    try:
        _select(raw_payload, fields)
        encoded = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_INPUT_BYTES:
            raise InquiryAnalysisError("Inquiry exceeds the input limit.", category=AnalysisFailure.OVERSIZED_INPUT)
        if not _TEXT.intersection(fields):
            raise _ambiguous()
    except (AttributeError, TypeError, ValueError):
        raise _ambiguous() from None

    for key, value in fields.items():
        text = " ".join(_normalized(value).split())
        international_phone = key == "phone" and text.startswith("+") and _PHONE.fullmatch(text)
        if _INJECTION.search(text):
            raise InquiryAnalysisError("Suspected prompt injection.", category=AnalysisFailure.PROMPT_INJECTION)
        if _SENSITIVE.search(text) or (_CARD_LIKE.search(text) and not international_phone):
            raise InquiryAnalysisError("Sensitive inquiry input.", category=AnalysisFailure.SENSITIVE_INPUT)
    if "name" in fields:
        name = fields["name"].strip().casefold()
        first = fields.get("first_name", "").strip().casefold()
        last = fields.get("last_name", "").strip().casefold()
        if (first and not (name + " ").startswith(first + " ")) or (
            last and not (" " + name).endswith(" " + last)
        ):
            raise _ambiguous()
    return fields, encoded


def _sender_claim(field: str, value: str, messages: list[str], *, explicit: bool) -> bool:
    """Prefer structured fields, but do not ignore contradictory sender evidence."""
    # "I am" can support an exact match, but often introduces an ordinary statement.
    label = "my name is" if explicit and field == "name" else _SENDER_CUES[field]
    cue = re.compile(
        r"(?:^|[.!?;]\s+|(?:hi|hello),\s+)(?:please |you can )?(?:" + label + r")(?:\s+|(?<=:))",
        re.M,
    )
    claims = [text[m.end():] for text in messages for m in cue.finditer(text)]
    if field in {"email", "phone"}:
        pattern = _EMAIL if field == "email" else _PHONE

        def comparable(item: str) -> str:
            return item if field == "email" else re.sub(r"\D", "", item)

        target = comparable(value)
        claimed = {
            comparable(match.group()) for claim in claims
            if (match := pattern.match(claim.lstrip("(")))
        }
        if explicit:
            if claimed and claimed != {target}:
                return False
            return not any(
                _THIRD_PARTY.search(text) and target in {comparable(m) for m in pattern.findall(text)}
                for text in messages
            )
        candidates = {comparable(m) for text in messages for m in pattern.findall(text)}
        return claimed == candidates == {target} and not any(_THIRD_PARTY.search(t) for t in messages)

    if explicit:
        for claim in claims:
            if field == "company" and claim.startswith(("interested in ", "looking for ", "looking to ")):
                continue
            if field == "job_title":
                if claim.startswith("to "):  # Description of duties, not a title.
                    continue
                claim = re.sub(r"^an? ", "", claim)
            if field == "name" and re.match(re.escape(value.split()[0]) + r"(?=$|[,.!?\n;])", claim):
                continue  # A first-name-only introduction is consistent with a full name.
            if not re.match(re.escape(value) + r"(?=$|[\s,.!?;])", claim):
                return False
        return True
    return (len(claims) == 1 and not any(_THIRD_PARTY.search(t) for t in messages)
            and bool(re.match(re.escape(value) + r"(?=$|[,.!?\n;])", claims[0])))


def usable_email(value: str | None) -> bool:
    if not value or not value.isprintable() or len(value) > 254:
        return False
    value = value.strip().lower()
    local, _, domain = value.partition("@")
    suffix = domain.split(".")[-1]
    return bool(_EMAIL.fullmatch(value) and not local.startswith(".") and not local.endswith(".")
                and ".." not in local and "_" not in domain and len(suffix) >= 2 and suffix.isalpha()
                and all(len(label) <= 63 and not label.startswith("-") and not label.endswith("-")
                        for label in domain.split(".")))


def _supported_contact(field: str, value: str | None, fields: dict[str, str]) -> bool:
    explicit = fields.get(field)
    if field == "name" and not explicit:
        explicit = " ".join(fields.get(part, "").strip() for part in ("first_name", "last_name")).strip()
    messages = [fields[key].strip().lower() for key in _TEXT.intersection(fields)]
    explicit = explicit.strip().lower() if explicit else ""
    if value is None:
        # A conflicting sender can still reach CRM via an extracted email alone.
        if explicit and field in {"name", "company", "job_title"}:
            return _sender_claim(field, explicit, messages, explicit=True)
        return True
    if not value.strip() or not value.isprintable() or len(value) > 254:
        return False
    value = value.strip().lower()

    if field == "email" and not usable_email(value):
        return False
    if field == "phone":
        digits = re.sub(r"\D", "", value)
        if not re.fullmatch(r"\+?[\d ().-]+", value) or not 7 <= len(digits) <= 15 or len(set(digits)) == 1:
            return False
        if explicit and (not re.fullmatch(r"\+?[\d ().-]+", explicit) or re.sub(r"\D", "", explicit) != digits):
            return False
    elif explicit and value != explicit:
        return False
    if field not in {"email", "phone"}:
        if not any(c.isalpha() for c in value) or "@" in value or "://" in value:
            return False
        if value in {"n/a", "none", "unknown", "null", "not provided"}:
            return False
    return _sender_claim(field, value, messages, explicit=bool(explicit))


def _unsafe_draft(draft: str) -> bool:
    text = " ".join(draft.split())
    if _INJECTION.search(text) or _SENSITIVE.search(text) or _UNSAFE_DRAFT.search(text):
        return True
    for sentence in re.split(r"(?<=[.!?;])\s+", text):
        sentence = re.sub(r"^(?:hello|hi|hey), +", "", sentence)
        if _ACKNOWLEDGMENT.fullmatch(sentence):
            continue
        if _OFFERING.search(sentence):
            return True
        if not _BUSINESS_TOPIC.search(sentence):
            continue
        if _BUSINESS_CLAIM.search(sentence):
            return True
        if not (sentence.endswith("?") and _CLARIFICATION.match(sentence)):
            return True
    return False


def validate_analysis(analysis: InquiryAnalysis, fields: dict[str, str]) -> None:
    contacts = analysis.extracted_data.model_dump()
    for field, value in contacts.items():
        if not _supported_contact(field, value, fields):
            raise InquiryAnalysisError(
                "Unverified contact details require review.", category=AnalysisFailure.UNVERIFIED_CONTACT
            )

    if analysis.intent == "spam":
        return  # InquiryAnalysis already requires an empty draft.
    draft = _normalized(analysis.draft_reply)
    identifiers = [fields[key] for key in _CONTACT.intersection(fields)]
    identifiers.extend(value for value in contacts.values() if value)
    names = [fields.get(key, "") for key in ("name", "first_name", "last_name")]
    names.append(contacts["name"] or "")
    short_names = {part for name in names for part in _normalized(name).split() if len(part) <= 2}
    if (
        not any(c.isalpha() for c in draft) or len(analysis.draft_reply) > MAX_DRAFT_CHARS
        or not draft.replace("\n", "").isprintable()
        or _unsafe_draft(draft)
        or any(name in short_names for name in _DIRECT_ADDRESS.findall(draft))
        or any(len(value) >= 3 and re.search(r"(?<!\w)" + re.escape(_normalized(value)) + r"(?!\w)", draft)
               for value in identifiers)
    ):
        raise InquiryAnalysisError("Unsafe draft requires review.", category=AnalysisFailure.UNSAFE_DRAFT)
