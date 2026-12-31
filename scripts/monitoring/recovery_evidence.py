"""Conservative, structured evidence for retrying source-only failures."""
import re


def transient_source_reason(message: str) -> str | None:
    """Allow only explicit temporary failures; all other errors need review."""
    if not isinstance(message, str):
        return None
    # Never turn access controls or rate limits into an automated retry.
    if re.search(r"\bHTTP (?:401|403|429)\b|robots\.txt|challenge", message, re.I):
        return None
    match = re.match(r"^HTTP (500|502|503|504):", message)
    if match:
        return "http_" + match.group(1)
    if re.match(r"^(?:TimeoutError|URLError):", message) and re.search(
        r"timed? out|temporary failure in name resolution|connection (?:reset|refused)", message, re.I
    ):
        return "network_transient"
    return None


def retry_evidence(phase: str, reasons: list[str | None]) -> dict:
    allowed = {"http_500", "http_502", "http_503", "http_504", "network_transient"}
    valid = bool(reasons) and all(reason in allowed for reason in reasons)
    return {"version": 1, "phase": phase, "retry_safe": valid,
            "reasons": sorted(set(reasons)) if valid else []}
