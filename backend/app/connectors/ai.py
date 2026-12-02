"""AI provider connector -- moves the Anthropic API key out of the
ANTHROPIC_API_KEY environment variable and into the connector registry
(2026-09-19), so it's encrypted at rest via crypto.py, write-only over
the API, and configured through Administration exactly like Liongard and
SMTP already are.

**Why this is a product decision, not tidiness (Jarrod's framing,
recorded here so a future reader doesn't mistake this for a refactor):**
WinGRC is AGPL software other MSPs deploy. `.env.example` documented
`ANTHROPIC_API_KEY=` directly, which taught every reader of the reference
deployment "put your API keys in a plaintext file next to the code" --
the opposite of every other third-party credential in this product, all
of which already go through crypto.py's Fernet-encrypted,
IntegrationConnection-backed pattern. The AI key was the sole exception,
and it carries a billing exposure on top of the usual data one.

**Closes an explicitly-deferred item, not new scope.** docs/roadmap.md's
document-ingestion Done entry already named exactly what this would take
("an explicit-key AnthropicProvider constructor instead of the SDK's
implicit env read, a new paid test-completion action, and a decision
about whether Settings.ai_provider keeps existing or is replaced by 'is
there an integration_connection row for key=ai'") and deferred it as a
separate follow-up. This is that follow-up.

**Environment-variable fallback: dropped, not kept (2026-09-19,
decided here).** The real argument for keeping one -- a secret-manager or
air-gapped deployment injecting at the env layer -- doesn't actually need
it: Liongard and SMTP already require entering their credentials through
Administration with no env-var alternative, and an operator with a secret
manager can inject at the database layer (seed IntegrationConnection
directly, or script the same PUT this screen uses) exactly as easily.
Keeping a parallel env-var path would mean a precedence question (which
wins?), a UI that could show one value while a stale env var silently
overrides it, and a second way to misconfigure this that Liongard/SMTP
don't have. Dropped for the same reason those two were never given one:
one path, no ambiguity.

**Only "anthropic" is offered as a Provider choice.** config.py's own
comment (before this change) already named azure_openai/local as planned
but unimplemented -- get_ai_provider()'s registry has only ever
constructed AnthropicProvider. Rendering options that would 500 on
selection is worse than not offering them; help_text says the rest are
planned.

**Per-request resolution, no cache.** ai/__init__.py:get_ai_provider()
decrypts and reconstructs the provider on every call -- document
ingestion (the only caller) is a rare, human-initiated, already-slow
action (upload documents, wait several seconds for a completion); the
extra DB round-trip + Fernet decrypt is immeasurable next to that. Not
cached, and deliberately so: a cache needs an invalidation story (does
changing the credential in Administration take effect immediately, or
only after some TTL/restart?), and there's no real need driving one yet.
Revisit only if a second, higher-frequency caller appears -- don't build
a cache pre-emptively without a concrete invalidation requirement to
design against.

**run_completion() is the one place that actually calls the Anthropic
SDK** -- used by both this module's own test_connection (a minimal, cheap
real completion, mirroring connectors/smtp.py's "test_connection and the
real send both go through one function" discipline) and
ai/anthropic_.py:AnthropicProvider.complete() (the real ingestion path),
so the two can never report a given failure differently. Error
categorization (auth/rate-limit/network/model-not-found) is built from
the real anthropic SDK's exception hierarchy
(anthropic._exceptions, confirmed by reading the installed package's
source rather than guessed from memory or the published docs) -- never a
generic "failed", matching connectors/liongard.py's LiongardAPIError and
connectors/smtp.py's SmtpConnectionError precedent.

The `anthropic` import is lazy (inside run_completion(), not this
module's top level) so this module -- and therefore the whole connector
registry, which connectors/__init__.py:_build_registry() imports
unconditionally regardless of which connectors are actually configured --
stays importable on a deployment that hasn't installed the `[ai]` extras
at all. ai/anthropic_.py's own pre-existing "anthropic package not
installed" friendly error moved here for the same reason: this is now
the one place that actually does `import anthropic`.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import ConfigField, ConfigFieldOption, ConnectorSpec, ConnectorTestResult

_DEFAULT_MODEL = "claude-sonnet-4-6"
# azure_openai / local: planned (see CLAUDE.md's BYO-AI note, config.py's
# former comment), not implemented -- offering them here would 500 on
# selection. Extend this set only alongside real construction logic in
# ai/__init__.py:get_ai_provider(), never on its own.
_SUPPORTED_PROVIDERS = frozenset({"anthropic"})
_TEST_MAX_TOKENS = 10


class AIConfigError(Exception):
    """The stored config/credential itself is unusable (unrecognized
    provider, no API key) -- nothing was even attempted. Mirrors
    connectors/smtp.py's SmtpConfigError."""


class AIConnectionError(Exception):
    """A specific, human-readable explanation of why a call to the AI
    provider failed -- auth, rate limit, network, or model unavailable --
    never a generic "failed". Matches connectors/smtp.py's
    SmtpConnectionError / connectors/liongard.py's LiongardAPIError."""


@dataclass(frozen=True)
class AISettings:
    provider: str
    model: str
    api_key: str


def parse_settings(config: dict, credential: dict) -> AISettings:
    """Validates and normalizes stored config/credential into a typed
    settings object -- called by both test_connection and
    ai/__init__.py:get_ai_provider() so the two can never drift on what
    "valid" means. Raises AIConfigError with a specific message for
    anything wrong.
    """
    provider = str(config.get("provider") or "anthropic").strip().lower()
    if provider not in _SUPPORTED_PROVIDERS:
        raise AIConfigError(
            f"AI provider {provider!r} is not implemented yet -- supported: "
            f"{sorted(_SUPPORTED_PROVIDERS)}."
        )
    # Blank/unset model defaults rather than errors -- "default to the
    # current value, let it be overridden" (the task's own instruction),
    # not a required field an admin must fill in to get today's behavior.
    model = str(config.get("model") or "").strip() or _DEFAULT_MODEL
    api_key = str(credential.get("api_key") or "").strip()
    if not api_key:
        raise AIConfigError("API key is not set.")
    return AISettings(provider=provider, model=model, api_key=api_key)


# How many model calls a request may make, set here rather than left to
# the SDK (2026-12-02). The SDK's default is 2 retries and a 10-minute
# timeout, so a ten-page with-research generate (1 document call + 10 page
# calls) could make 33 calls, each one billed if it got as far as
# generating, without anything in the product asking for a retry.
#
# - The SDK retries nothing (max_retries=0).
# - WinGRC retries a call once, and only when Anthropic refused it before
#   generating anything: 429 (rate limited) and 529 (overloaded). Those
#   are not billed, so a ten-page generate still makes at most 11 billed
#   calls, and at most 22 requests in all.
# - A timeout is never retried. The call may have been generating, and so
#   billed, and a second try at the same input usually times out again.
#   Anything else (400, 401, 500, a dropped connection) fails the call.
#
# Measured on live (claude-sonnet-4-6, docs/roadmap.md, "The with-research
# generate timed out at 60 s on live"): the document call took 66 s, and
# 154 s on a larger CRM; a page call 34 s; suggest-urls 11 s. So the
# generate job sets 300 s for the document call (about twice the slowest
# seen) and 120 s for a page (about 3.5 times). DEFAULT_TIMEOUT_SECONDS is
# for every other caller, all of them short calls behind a request.
# tests/test_ai_connector.py holds the retry count and both statuses.
MAX_RETRIES = 1
RETRY_STATUSES = frozenset({429, 529})
_RETRY_WAIT_DEFAULT_SECONDS = 20.0
_RETRY_WAIT_MAX_SECONDS = 60.0
DEFAULT_TIMEOUT_SECONDS = 120.0


def _retry_wait(exc) -> float:
    """Anthropic's retry-after header when it sends one, within bounds."""
    try:
        value = float(exc.response.headers.get("retry-after", ""))
    except (AttributeError, TypeError, ValueError):
        return _RETRY_WAIT_DEFAULT_SECONDS
    return min(max(value, 1.0), _RETRY_WAIT_MAX_SECONDS)


def _sleep(seconds: float) -> None:  # a seam for tests
    import time

    time.sleep(seconds)


def run_completion(
    settings: AISettings,
    system: str,
    user: str,
    max_tokens: int,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """The one place that actually calls the Anthropic SDK -- see this
    module's own docstring for why both test_connection and the real
    ingestion path (ai/anthropic_.py) go through here rather than each
    having their own copy. The retry count and timeout are this module's
    MAX_RETRIES and the caller's `timeout`, never the SDK's defaults.
    """
    try:
        import anthropic as _anthropic
    except ImportError as e:
        raise AIConnectionError(
            "anthropic package not installed. Run: pip install 'wingrc-backend[ai]'"
        ) from e

    client = _anthropic.Anthropic(api_key=settings.api_key, max_retries=0, timeout=timeout)
    retries = 0
    while True:
        try:
            msg = client.messages.create(
                model=settings.model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            break
        except _anthropic.APIStatusError as e:
            if e.status_code in RETRY_STATUSES and retries < MAX_RETRIES:
                retries += 1
                _sleep(_retry_wait(e))
                continue
            raise _categorize(_anthropic, settings, e, timeout) from e
        except _anthropic.APIConnectionError as e:
            raise _categorize(_anthropic, settings, e, timeout) from e
    return msg.content[0].text


def _categorize(
    _anthropic, settings: AISettings, e: Exception, timeout: float
) -> AIConnectionError:
    if isinstance(e, _anthropic.AuthenticationError):
        return AIConnectionError(
            "Anthropic rejected the API key (HTTP 401) -- check it's active and correctly entered."
        )
    if isinstance(e, _anthropic.PermissionDeniedError):
        return AIConnectionError(
            f"Anthropic denied access (HTTP 403) -- this key may not have permission for "
            f"model {settings.model!r}, or for the API at all."
        )
    if isinstance(e, _anthropic.RateLimitError):
        return AIConnectionError(
            "Anthropic rate-limited this request (HTTP 429), and again on the one retry "
            "-- wait a moment and try again."
        )
    if isinstance(e, _anthropic.NotFoundError):
        return AIConnectionError(
            f"Anthropic returned HTTP 404 -- model {settings.model!r} may not exist or "
            "isn't available to this account."
        )
    if isinstance(e, _anthropic.APITimeoutError):
        return AIConnectionError(
            f"Timed out: the call to Anthropic did not finish within {timeout:.0f} s, "
            "and a timed-out call is not retried."
        )
    if isinstance(e, _anthropic.APIStatusError):
        # Catch-all for any other 4xx/5xx this module doesn't name
        # individually (e.g. BadRequestError, OverloadedError) -- still a
        # specific status code and Anthropic's own message, never a bare
        # "failed".
        retried = " (after one retry)" if e.status_code in RETRY_STATUSES else ""
        return AIConnectionError(f"Anthropic returned HTTP {e.status_code}{retried}: {e.message}")
    return AIConnectionError(f"Could not reach Anthropic: {e}")


def _test_connection(
    config: dict, credential: dict, test_input: str | None = None
) -> ConnectorTestResult:
    """A minimal real completion call -- cheap (10 max_tokens) and short --
    not just a connectivity check, since there is no separate "connect"
    step for an HTTPS API call the way SMTP has one. test_input is unused
    (this connector takes no extra input; see CONNECTOR.test_input_label
    below), accepted only to match the shared TestConnectionFn signature.
    """
    try:
        settings = parse_settings(config, credential)
    except AIConfigError as e:
        return ConnectorTestResult(ok=False, message=str(e))

    try:
        run_completion(
            settings,
            "You are a connectivity test.",
            "Reply with exactly the word OK.",
            _TEST_MAX_TOKENS,
        )
    except AIConnectionError as e:
        return ConnectorTestResult(ok=False, message=str(e))

    return ConnectorTestResult(ok=True, message=f"Connected to Anthropic ({settings.model}).")


CONNECTOR = ConnectorSpec(
    key="ai",
    name="AI Provider",
    config_fields=(
        ConfigField(
            name="provider",
            label="Provider",
            type="select",
            options=(ConfigFieldOption(value="anthropic", label="Anthropic"),),
            help_text=(
                "Azure OpenAI (GCC High) and a local-model backend are planned but not "
                "implemented yet."
            ),
        ),
        ConfigField(
            name="model",
            label="Model",
            required=False,
            help_text=(
                f"Defaults to {_DEFAULT_MODEL} if left blank -- override for a cheaper or "
                "more capable tier."
            ),
        ),
    ),
    credential_fields=("api_key",),
    hint_field="api_key",
    test_connection=_test_connection,
    help_text=(
        "Used for AI-assisted document ingestion (baseline extraction from vendor CRMs/"
        "PDFs). Generate an API key from your Anthropic Console. CUI-sensitive deployments: "
        "confirm this meets your data-handling requirements before enabling -- see "
        "CLAUDE.md's BYO-AI note."
    ),
    kind="ai",
)
