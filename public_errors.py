"""
public_errors.py: ONE place that turns a failure into words a person may see.

kept code, tracebacks and SQL off the Run Implementation page; the Ask page and the page actions that catch ANY
error still showed the exception's own text -- driver messages, the SQL, table and column names, HTTP bodies. Every
such place now asks this module: the technical detail goes to the SERVER log under a short reference, and the person
gets a plain sentence that carries the same reference, so an administrator can find the detail.

Plain messages our own code writes for a person (a ValueError such as "Type a question first.") do not need this;
it is for errors whose text we did not write.
"""
import logging
import uuid
from typing import Optional, Union

logger = logging.getLogger("byod.public_errors")

DETAIL_LIMIT = 4000   # characters of technical detail kept with a record (ai_query_log.error_detail)


def detail(error: Union[BaseException, str, None]) -> str:
    """The technical detail of an exception (its type and text) or a stored error string, capped -- for the server
    log and admin-only records, never for a page."""
    if error is None:
        return ""
    text = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
    return text[:DETAIL_LIMIT]


def new_reference() -> str:
    return uuid.uuid4().hex[:8]


def public_message(sentence: str, error: Union[BaseException, str, None], reference: Optional[str] = None) -> str:
    """Log the detail with a reference; return `sentence` + where the detail is. `sentence` must be plain words."""
    ref = reference or new_reference()
    logger.warning("[ref %s] %s -- %s", ref, sentence, detail(error))
    return f"{sentence} The technical details are kept in the server log (reference {ref})."


def failed(what: str, error: Union[BaseException, str, None]) -> str:
    """'<what> did not complete.' + the reference -- for a page action that failed."""
    return public_message(f"{what} did not complete.", error)
