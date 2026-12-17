"""Claire's own lines in the customer stage. Script questions and closing messages come from TPV360
and are never reworded. Change wording only here (tests import these constants)."""

ACK = "Thank you."
# Varied acknowledgements, picked deterministically (no randomness). Positive answers / values:
ACKS = ("Thank you.", "Got it.", "Great, thank you.", "Perfect, thanks.")
# After a "no" that continues the script (never "Perfect" or "Great" after a refusal):
NEUTRAL_ACKS = ("Okay.", "Understood.", "Alright, thank you.")
TAKE_YOUR_TIME = "Sure, take your time."
BACK_TO_SCRIPT = "Let's continue with the verification."
UPDATED = "Thank you, I've updated that."
REASK_YES_NO = "Sorry, I just need a yes or no for this one."
REASK_VALUE = "Sorry, I didn't catch that."
ASK_FULL_NAME = "Could you please tell me your full name, first and last?"
ASK_SPELL = "Could you spell your {part} for me, please?"
ASK_SPELL_AGAIN = "Sorry, I didn't quite get that. Could you spell your {part} once more, slowly?"
ADDRESS_ASK_FULL = "Thank you. Could you give me the full address, with the {parts}?"
ADDRESS_ASK_MISSING = "Thank you. Could you also give me the {parts}?"
ADDRESS_ASK_MISSING_AGAIN = (
    "Sorry, I didn't catch the {parts}. Could you say that once more, please?"
)
ADDRESS_ZIP_AGAIN = "Sorry, I didn't catch the ZIP code. Could you say it digit by digit, please?"
ADDRESS_REPEAT = "I may have misheard. Could you repeat the {parts}, please?"
ADDRESS_REPEAT_SLOW = "Sorry, I still didn't get that. Could you say the {parts} once more, slowly?"
REPEAT_VALUE = "I may have misheard. Could you repeat your {label}, please?"
REPEAT_VALUE_SLOW = (
    "Sorry, I still didn't get that. Could you say your {label} slowly, one digit at a time?"
)
OFFER_UPDATE = "Would you like to update the {label} we have on file?"
ASK_CORRECT = "What is the correct {label}?"
READBACK = "Just to confirm, that's {value}. Is that correct?"
PERMISSION = "Do I have your permission to update your {label} to {value}?"
HOLD_EDIT = "One moment while I update that."
EDIT_FAILED = (
    "I'm sorry, I couldn't update that right now. "
    "A representative will follow up with you. Goodbye."
)
HOLD_FINAL = "Thank you. Please hold for a moment while I complete your verification."
HOLD_DECLINE = "Thank you. Please hold for a moment."

PART_WORDS = {
    "street": "street address",
    "unit": "apartment or unit",
    "city": "city",
    "county": "county",
    "state": "state",
    "zip": "ZIP code",
}


def join(*parts: str) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


def list_words(items: list[str]) -> str:
    """['street address', 'ZIP code'] -> 'street address and ZIP code'."""
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


GENERIC_GOODBYE = "Thank you for your time. A representative will follow up with you. Goodbye."
