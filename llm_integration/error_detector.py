"""Error detection for LLM host connection issues."""

import re

# Request-side errors: the host is healthy, the request itself is too large
# or otherwise invalid. Resetting the host cannot help, and retrying the same
# request will fail identically.
CONTEXT_OVERFLOW_PATTERNS = [
    "exceed_context_size_error",
    "exceeds the available context size",
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "prompt is too long",
    "too many tokens",
]


def is_context_overflow_error(error: Exception) -> bool:
    """Detect errors caused by the prompt exceeding the host's context size."""
    error_msg = str(error).lower()
    return any(p in error_msg for p in CONTEXT_OVERFLOW_PATTERNS)


def is_fatal_host_error(error: Exception) -> bool:
    """
    Detect errors indicating LLM host is in bad state requiring reset.

    Fatal errors include:
    - Proxy errors: "proxy error", "could not establish connection"
    - Server errors: HTTP 502/503/504, "InternalServerError"
    - Connection errors after retry exhaustion

    Args:
        error: Exception to analyze

    Returns:
        True if error indicates host needs reset, False otherwise
    """
    error_msg = str(error).lower()

    # Context-size overflow is a request problem, never a host problem
    if is_context_overflow_error(error):
        return False

    # Check for fatal error patterns
    fatal_patterns = [
        "proxy error",
        "could not establish connection",
        "internalservererror",
        "connection refused",
        "connection reset",
        "connection aborted",
        "network is unreachable",
    ]

    # HTTP status codes: match as standalone numbers only, so token counts
    # such as "175047" are not mistaken for a 504.
    if re.search(r"(?<!\d)50[234](?!\d)", error_msg):
        return True

    # Check if any fatal pattern matches
    for pattern in fatal_patterns:
        if pattern in error_msg:
            return True

    # Not a fatal host error
    return False
