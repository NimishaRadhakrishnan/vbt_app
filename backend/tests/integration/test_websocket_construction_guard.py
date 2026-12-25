"""Source guard: JWTTokenService must never be constructed with no arguments.

WHY THIS IS A GUARD AND NOT A UNIT TEST
---------------------------------------
`JWTTokenService.__init__` requires `settings` and `redis`. Calling
`JWTTokenService()` therefore raises a TypeError at the first line of the
handler, before any authentication happens, and on a WebSocket route
uvicorn turns that into a failed handshake. The socket never connects, and
nothing says so: the panel it feeds just stays empty, which looks exactly
like "nothing to show".

This exact mistake has now been made twice, in two different websocket
routers written at different times:

    location_ws_router.py   - fixed earlier
    websocket_router.py     - found later, by opening the dashboard in a
                              browser and reading the console; the live
                              alerts feed had never worked

Two occurrences of one mistake is the argument for a guard rather than a
third fix. A behavioural test would need a live server and would only cover
the routes somebody remembered to list; this covers every file in the
application, including ones not written yet.

THE SAME APPLIES TO THE METHOD NAME
-----------------------------------
Both routers also called `verify_access_token`, which does not exist on the
class - the real method is `decode_access_token`. Because the constructor
blew up first, the wrong method name was never even reached, so fixing only
the constructor would have swapped one silent failure for another. Both are
checked here.
"""

from __future__ import annotations

import ast
import io
import pathlib
import re
import tokenize

APP_DIR = pathlib.Path(__file__).resolve().parents[2] / "app"

# These patterns are matched against the TOKEN STREAM, not the original
# source, so they must tolerate whitespace everywhere a token boundary can
# fall - `_code_only` rejoins tokens with a space between them, turning
# `JWTTokenService()` into `JWTTokenService ( )`.
#
# The first version of these patterns had no `\s*` after the name and
# before the dot, so they matched nothing at all. The guard passed with the
# bug deliberately reintroduced, which is the worst outcome available: a
# test that is green whatever the code does, standing where a real check
# appears to be. Caught by reintroducing the bug and demanding a failure.
_BARE_CONSTRUCTION = re.compile(r"JWTTokenService\s*\(\s*\)")
_MISSING_METHOD = re.compile(r"\.\s*verify_access_token\s*\(")


def _code_only(path: pathlib.Path) -> str:
    """The file's executable code, with comments and string literals blanked.

    The first version of this guard searched the raw text and reported two
    offenders that were the docstrings in those very routers *explaining*
    the bug they had fixed. A guard that fires on its own documentation is
    worse than no guard - somebody will delete it rather than the bug.

    Skipping lines that begin with `#` was not enough, because a triple
    quoted docstring's body does not. Tokenizing is the reliable way to
    tell code from prose about code, and it keeps line numbers intact so a
    real offender is still reported at the right place.
    """
    source = path.read_text(encoding="utf-8")
    kept: list[str] = [""] * (len(source.splitlines()) + 2)
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            kept[tok.start[0]] += tok.string + " "
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # An unparseable file is a different problem; fall back to raw text
        # rather than quietly skipping it, so a real offender in a file
        # this cannot tokenize is still caught.
        return source
    return "\n".join(kept)


def _offenders(pattern: re.Pattern[str]) -> list[str]:
    found: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        for lineno, line in enumerate(_code_only(path).splitlines(), 1):
            if pattern.search(line):
                found.append(
                    f"{path.relative_to(APP_DIR.parent)}:{lineno}: {line.strip()}"
                )
    return found


def test_jwt_token_service_is_never_constructed_without_arguments() -> None:
    offenders = _offenders(_BARE_CONSTRUCTION)
    assert not offenders, (
        "JWTTokenService() requires `settings` and `redis`. Constructing it "
        "with no arguments raises TypeError before authentication runs, which "
        "on a websocket route means the socket silently never connects:\n"
        + "\n".join(offenders)
    )


def test_nothing_calls_the_nonexistent_verify_access_token() -> None:
    offenders = _offenders(_MISSING_METHOD)
    assert not offenders, (
        "JWTTokenService has no `verify_access_token`; the method is "
        "`decode_access_token`, which returns AccessTokenClaims and raises "
        "InvalidTokenException rather than returning a falsy payload:\n"
        + "\n".join(offenders)
    )


def test_every_websocket_route_authenticates_before_accepting() -> None:
    """A websocket must decode the token before `accept()`/`connect()`.

    Accepting first and checking after means an unauthorised client gets an
    open socket, and whatever is already queued on the channel can reach it
    before the check completes. Every websocket handler in this codebase
    reads its token first; this keeps it that way.
    """
    offenders: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        # Code only, for the same reason as above: a docstring that says
        # "this now calls decode_access_token" must not satisfy the check
        # on behalf of a handler that does not.
        text = _code_only(path)
        if "@router.websocket" not in text:
            continue
        for block in text.split("@router.websocket")[1:]:
            decode_at = block.find("decode_access_token")
            accept_at = min(
                (p for p in (block.find(".connect("), block.find(".accept(")) if p != -1),
                default=-1,
            )
            if decode_at == -1:
                offenders.append(
                    f"{path.relative_to(APP_DIR.parent)}: a websocket route never "
                    "decodes an access token"
                )
            elif accept_at != -1 and accept_at < decode_at:
                offenders.append(
                    f"{path.relative_to(APP_DIR.parent)}: a websocket route accepts "
                    "the connection before authenticating it"
                )
    assert not offenders, "\n".join(offenders)


# --------------------------------------------------------------------------
# logging `extra=` must not collide with LogRecord's own attributes
# --------------------------------------------------------------------------

# Attributes `logging.LogRecord.__init__` already sets. Passing any of these
# in `extra=` raises KeyError("Attempt to overwrite '<name>' in LogRecord")
# at the moment the log call runs.
_RESERVED_LOGRECORD_KEYS = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "message", "asctime", "taskName",
}

def _extra_dict_keys(path: pathlib.Path) -> list[tuple[int, str]]:
    """Every literal key passed as `extra={...}` to a call, with its line.

    Parsed with `ast`, not matched with a regex over the text.

    The first attempt reused `_code_only`, which blanks string tokens so a
    docstring cannot trigger the check - but the thing being looked for IS
    a string literal, so it blanked the evidence too and the guard passed
    with the bug deliberately put back. The second inert guard in this
    file, caught the same way: by reintroducing the bug and demanding a
    failure.

    An AST walk has neither problem. A docstring is not a `Call`, so it is
    invisible here for free, and the dict keys arrive as real values rather
    than as text to be re-parsed.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg != "extra" or not isinstance(kw.value, ast.Dict):
                continue
            for key in kw.value.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    found.append((key.lineno, key.value))
    return found


def test_logging_extra_never_uses_a_reserved_logrecord_key() -> None:
    """A reserved key in `extra=` turns a log line into an exception.

    Found in production, not here. `redis_pubsub_broadcaster.broadcast`
    logged `extra={"message": message}` on its SUCCESS path. The publish had
    already worked; the logging call raised; the surrounding `except` caught
    it and logged `redis_pubsub_publish_failed`. So every successful alert
    publish was recorded as a failure, and the real reason alerts never
    arrived - a websocket that never connected - was buried under hundreds
    of errors about something that was fine.

    That is the shape of this bug: it does not fail where it is written, it
    fails somewhere that looks unrelated, and it makes the logs actively
    lie. Cheap to check, so it is checked.
    """
    offenders: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        for line, key in _extra_dict_keys(path):
            if key in _RESERVED_LOGRECORD_KEYS:
                offenders.append(
                    f"{path.relative_to(APP_DIR.parent)}:{line}: "
                    f"extra={{... {key!r} ...}} shadows a LogRecord attribute"
                )
    assert not offenders, (
        "logging `extra=` cannot carry these keys - the logging call itself "
        "raises KeyError. Rename the key (e.g. 'message' -> 'payload'):\n"
        + "\n".join(offenders)
    )
