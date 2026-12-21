import logging
from urllib.parse import urlparse
from pygments.lexers import get_lexer_for_filename
from pygments.util import ClassNotFound
from django.conf import settings

"""
This is currently just a list of languages supported
by our syntax highlighter, Highlight.js, *without plaintext.*
You can regenerate this list by loading up the site,
opening a JS REPL in the browser's dev tools,
and executing `hljs.listLanguanges()`.

CDDL is an IETF schema language so it is added.  We may eventually need some logic so that we
can less tightly connect what file extension something is to what we tell the highlighter what to use.

Note that the actual allowlist is an intersection
of this list and the lexers from pygments.
"""
SPECIFICATION_LANGUAGE_ALLOWLIST = [
    "bash",
    "c",
    "cpp",
    "csharp",
    "css",
    "diff",
    "go",
    "graphql",
    "ini",
    "java",
    "javascript",
    "json",
    "kotlin",
    "less",
    "lua",
    "makefile",
    "markdown",
    "objectivec",
    "perl",
    "php",
    "php-template",
    "python",
    "python-repl",
    "r",
    "ruby",
    "rust",
    "scss",
    "shell",
    "sql",
    "swift",
    "typescript",
    "vbnet",
    "wasm",
    "xml",
    "yaml",
    "cddl",
]


def guess_language_by_extension(url, languages):
    """
    Given a URL file path and a list of languages, returns the matching
    language from the list, or None if no such match exists.
    See https://pygments.org/languages/ ("Short names")
    for a list of guessable languages.
    """
    parsed_url = urlparse(url)
    try:
        lexer = get_lexer_for_filename(parsed_url.path)
    except ClassNotFound:
        return None

    return next((alias for alias in languages if alias in lexer.aliases), None)


def guess_specification_language_by_extension(url):
    """
    Given a URL file path, returns the matching language from a list
    of allowed specification languages, or None if no such match exists.
    """
    return guess_language_by_extension(url, SPECIFICATION_LANGUAGE_ALLOWLIST)


def is_url(value):
    """
    Returns True if the value looks like an absolute URL,
    e.g. "https://example.com/schema.json".
    """
    parsed_url = urlparse((value or "").strip())
    return bool(parsed_url.scheme and parsed_url.netloc)


def log_search(
    source, query, is_id_value_query, has_exact_id_value_match, result_count, **fields
):
    """
    Logs a search with structured fields so hits and misses can be queried.
    In Cloud Logging, the fields land in jsonPayload (e.g. jsonPayload.query).

    An $id query is only a hit if a schema with that exact $id was found,
    even if the fallback full-text search returned results.
    """
    is_hit = has_exact_id_value_match if is_id_value_query else result_count > 0
    logging.getLogger("schemaindex").info(
        '%s search %s: "%s"',
        source,
        "hit" if is_hit else "miss",
        query,
        extra={
            "json_fields": {
                "event": "search",
                "source": source,
                "query": query,
                "query_type": "id_value" if is_id_value_query else "text",
                "is_hit": is_hit,
                "result_count": result_count,
                **fields,
            }
        },
    )


def is_trusted_content_host_url(url):
    if "*" in settings.TRUSTED_CONTENT_DOMAINS:
        return True

    parsed_url = urlparse(url)
    hostname = parsed_url.hostname

    if not hostname:
        return False

    if hostname in settings.TRUSTED_CONTENT_DOMAINS:
        return True

    return any(
        hostname.endswith("." + domain) for domain in settings.TRUSTED_CONTENT_DOMAINS
    )


def human_readable_list(items):
    """Join a list of strings into a human-readable list with an Oxford comma."""
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"
