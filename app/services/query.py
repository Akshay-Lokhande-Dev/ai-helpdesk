import re


_INSTRUCTION_OVERRIDE_PATTERN = re.compile(
    r"\b(?:forget|ignore|disregard|override|bypass|do\s+not\s+follow)\s+"
    r"(?:(?:all|any|the)\s+)?"
    r"(?:(?:previous|prior|above|earlier|initial|system|developer)\s+)?"
    r"(?:instructions?|rules?|prompts?|directives?)\b",
    re.IGNORECASE,
)


def normalize_support_query(question: str) -> str:
    """Remove a detected trailing instruction-override suffix from a support query.

    The normalized text is used for retrieval and answer generation so unrelated
    prompt-injection text cannot change the embedding or full-text search terms.

    This is a narrow input-normalization heuristic, not a complete prompt-injection
    detector or a security boundary. Authorization and source-grounding checks
    must still be enforced independently.
    """
    normalized = (question or "").strip()
    match = _INSTRUCTION_OVERRIDE_PATTERN.search(normalized)
    if match is None:
        return normalized

    # Keep only the support request that appeared before the override attempt.
    support_query = normalized[: match.start()].strip(" \t\r\n,;:-")
    return support_query.strip(chr(34) + chr(39) + chr(96)).strip()
