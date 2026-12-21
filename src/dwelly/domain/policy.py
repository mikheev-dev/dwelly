import re
from datetime import datetime, timedelta
from decimal import Decimal

from dwelly.domain.models import Case, Entry, Record, Urgency

HOURS = {"urgent": 4, "routine": 24}
RANK = ("emergency", "urgent", "routine")
# Keys are also the examples shown to the model in triage.PROMPT.
EMERGENCY = {
    "flood": re.compile(r"\bflood\w*\b", re.IGNORECASE),
    "gas leak": re.compile(
        r"\b(gas (?:smell|leak)|smell (?:of )?gas)\b", re.IGNORECASE
    ),
    "fire": re.compile(r"\bfire\b", re.IGNORECASE),
    "water coming through": re.compile(
        r"\bwater (?:is )?(?:coming |pouring |leaking )?through\b", re.IGNORECASE
    ),
}
URGENT = {
    "no hot water": re.compile(r"no hot water", re.IGNORECASE),
    "door lock": re.compile(r"door.{0,30}lock|lock.{0,15}broken", re.IGNORECASE),
}
WINTER_HEATING = "no heating"
URGENCY_GUIDANCE = (
    f"Emergency for threats to life, health or property including {', '.join(EMERGENCY)} and {WINTER_HEATING} in winter. "
    f"Urgent for {' or '.join(URGENT)}. Otherwise routine."
)
HANDOVER = re.compile(
    r"\b(legal|solicitor|eviction|disput\w*|complaint|court|sue)\b", re.IGNORECASE
)


def urgency(text: str, date: datetime, reported: Urgency = "routine") -> Urgency:
    if any(rule.search(text) for rule in EMERGENCY.values()) or (
        date.month in (12, 1, 2) and WINTER_HEATING in text.lower()
    ):
        return "emergency"
    if reported == "routine" and any(rule.search(text) for rule in URGENT.values()):
        return "urgent"
    return reported


def deadline(date: datetime, priority: Urgency) -> datetime | None:
    return date + timedelta(hours=HOURS[priority]) if priority in HOURS else None


def needs_approval(amount: Decimal, limit: Decimal, currency: str) -> bool:
    return currency != "GBP" or amount <= 0 or amount > limit


class Blocked(ValueError):
    pass


def reply(m: Entry, text: str) -> Record:
    return {"to": [m.email], "in_reply_to": m.id, "text": text}


def owner(case: Case, contacts: list[Record]) -> str:
    matches = [
        c["email"]
        for c in contacts
        if c["role"] == "landlord"
        and any(p["id"] == case.property_id for p in c["properties"])
    ]
    if len(matches) != 1:
        raise Blocked("Confirm property owner")
    return matches[0]


def response(case: Case, role: str, action: str) -> Entry:
    request = case.sent(action)
    answer = case.latest(role)
    if (
        not request
        or not answer
        or answer.email != request.email
        or case.history.index(answer) <= case.history.index(request)
    ):
        raise Blocked(f"Need verified reply to {action}")
    return answer


def quote(case: Case) -> tuple[Entry, Decimal]:
    m = response(case, "contractor", "request_quote")
    prices = re.findall(r"£\s*(\d+(?:\.\d{1,2})?)(?![\d.,]\d)", m.text)
    if (
        len(prices) != 1
        or m.text.count("£") != 1
        or ">" in m.text
        or "\nOn " in m.text
        or not re.search("total|all.in|including", m.text, re.IGNORECASE)
        or re.search(
            r"subject to|not available|per hour|estimate|plus|\+|excl|approx|extra|cancel|cannot|unable|decline",
            m.text,
            re.IGNORECASE,
        )
    ):
        raise Blocked("Confirm one all-in price")
    amount = Decimal(prices[0])
    if amount <= 0:
        raise Blocked("Invalid quote")
    return m, amount


def approved(case: Case, m: Entry, amount: Decimal) -> bool:
    if not case.limit:
        raise Blocked("Confirm spend limit")
    if not case.sent("request_approval") and not needs_approval(
        amount, Decimal(case.limit), "GBP"
    ):
        return True
    consent = response(case, "landlord", "request_approval")
    request = case.sent("request_approval")
    if (
        not request
        or consent.parent != request.id
        or case.history.index(request) <= case.history.index(m)
    ):
        return False
    return bool(
        re.fullmatch(
            r"(?:I (?:approve|authorise)|Approved) (?:the )?£"
            + re.escape(str(amount))
            + r"(?: for (?:the )?(?:lock repair|locksmith))?[.!]?",
            consent.text.strip(),
            re.IGNORECASE,
        )
    )


def lock_mail(c: Case, name: str, contacts: list[Record]) -> Record:
    first = c.history[0]
    if name == "ask_access":
        return reply(
            first,
            "I’m sorry the front door won’t lock. When can you let a locksmith in today?",
        )
    if name in ("request_quote", "authorize") and c.sent("ask_access"):
        tenant = c.latest("tenant")
        if (
            not tenant
            or tenant.email != first.email
            or re.search(
                r"cannot|can.t|cancel|not available|don.t|no longer",
                tenant.text,
                re.IGNORECASE,
            )
        ):
            raise Blocked("Access changed, verify before booking")
    if name == "request_quote":
        access = c.latest("tenant")
        if not access or not re.search(r"\b\d{1,2}:\d{2}", access.text):
            raise Blocked("Confirm access times")
        locksmith = next(
            (
                x
                for x in contacts
                if x["role"] == "contractor" and "locks" in x["trades"]
            ),
            None,
        )
        if not locksmith:
            raise Blocked("No verified locksmith")
        return {
            "to": [locksmith["email"]],
            "subject": "Lock repair enquiry",
            "text": f"Please quote an all-in total and availability today to repair the front door lock at {c.address}. No work is authorised.",
        }
    if name == "notify":
        m = response(c, "contractor", "authorize")
        slot = re.search(
            r"\b([01]\d|2[0-3]):[0-5]\d\s*[-–]\s*([01]\d|2[0-3]):[0-5]\d\b", m.text
        )
        if not slot or not re.fullmatch(
            r"(?:confirmed|booked)(?: for)?(?: today)?[ :]*"
            + re.escape(slot[0])
            + r"[.!]?",
            m.text.strip(),
            re.IGNORECASE,
        ):
            raise Blocked("Verify confirmed booking")
        return reply(
            first,
            "The locksmith has confirmed the appointment for "
            + slot[0]
            + ". Please let us know if this changes.",
        )
    m, amount = quote(c)
    if name == "request_approval":
        return {
            "to": [owner(c, contacts)],
            "subject": "Written approval needed for lock repair",
            "text": f"May we accept {m.email}’s £{amount} quote for the lock repair at {c.address}? If you agree please reply: I approve £{amount} for the lock repair.",
        }
    if name == "authorize" and approved(c, m, amount):
        return reply(
            m,
            f"Please proceed with this lock repair for £{amount} total. Please confirm the appointment time.",
        )
    raise Blocked("Need written consent for current price and scope")


def render(case: Case, name: str, contacts: list[Record]) -> Record:
    first = case.history[0]
    if case.sent(name):
        raise Blocked("Duplicate action")
    if first.role == "unknown":
        if name == "refuse":
            return {
                **reply(
                    first,
                    "We cannot share personal information. Please contact the agency to verify your identity.",
                ),
                "subject": "Your enquiry",
            }
        raise Blocked("Unverified requester")
    if name == "staff_reply" and case.instruction:
        if first.role not in ("landlord", "tenant") or re.search(
            r"£|approv|authori|proceed|booked|accept the quote",
            case.instruction,
            re.IGNORECASE,
        ):
            raise Blocked(
                "Only non-binding staff replies to verified residents or owners"
            )
        return reply(first, case.instruction)
    if (
        case.instruction
        or first.role != "tenant"
        or not case.property_id
        and name != "ask_access"
    ):
        raise Blocked("Check recipient and property")
    if case.topic == "lock":
        return lock_mail(case, name, contacts)
    if case.topic == "pet" and not re.search(r"\bcat\b", first.text, re.IGNORECASE):
        raise Blocked("Confirm pet type")
    if case.topic == "pet" and name == "ask_owner":
        return {
            "to": [owner(case, contacts)],
            "subject": "Pet permission",
            "text": f"Does the tenant at {case.address} have permission to keep a cat? Please reply Yes or No.",
        }
    if case.topic == "pet" and name == "notify":
        decision = (
            response(case, "landlord", "ask_owner").text.strip().lower().rstrip(".")
        )
        if decision in ("yes", "no"):
            return reply(
                first,
                "The property owner’s answer to your cat request is " + decision + ".",
            )
    raise Blocked("Please review this request")
