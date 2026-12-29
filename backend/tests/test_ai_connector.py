"""Tests for connectors/ai.py.

Unlike test_smtp_connector.py (a real local fake SMTP server -- protocol
negotiation genuinely needs one), there's no local fake Anthropic server
worth standing up here: the only thing to verify is that run_completion()
categorizes each of the real anthropic SDK's exception types into the
right AIConnectionError message, and that a successful call returns the
completion text. So the anthropic.Anthropic client itself is monkeypatched
to a fake that either raises a REAL anthropic exception instance (built
against the real httpx2.Request/Response the SDK's own exception classes
require -- not a stand-in class, so this stays honest to the real
exception hierarchy read from anthropic/_exceptions.py) or returns a
canned successful response shape.
"""

from __future__ import annotations

import anthropic
import httpx2
import pytest

from app.connectors import ai as ai_connector
from app.connectors.ai import (
    AIConfigError,
    AIConnectionError,
    AISettings,
    _test_connection,
    parse_settings,
    run_completion,
)

_REQUEST_URL = "https://api.anthropic.com/v1/messages"


@pytest.fixture(autouse=True)
def _no_real_wait(monkeypatch):
    """A 429 or 529 is retried after a wait; no test here waits for real."""
    monkeypatch.setattr(ai_connector, "_sleep", lambda _s: None)


def _status_error(cls, status_code: int, message: str, error_type: str = "error") -> Exception:
    """Builds a real instance of one of anthropic's APIStatusError subclasses
    -- these require a genuine httpx2.Request/Response pair to construct
    (status_code, request_id, type are all read off the response), so a
    bare `cls(message)` doesn't work."""
    request = httpx2.Request("POST", _REQUEST_URL)
    body = {"error": {"type": error_type, "message": message}}
    response = httpx2.Response(status_code, request=request, json=body)
    return cls(message, response=response, body=body)


def _connection_error(cls=anthropic.APIConnectionError, **kwargs) -> Exception:
    request = httpx2.Request("POST", _REQUEST_URL)
    if cls is anthropic.APITimeoutError:
        return cls(request=request)
    return cls(request=request, **kwargs)


class _FakeStream:
    """What `client.messages.stream(...)` returns: a context manager whose
    `text_stream` yields the text in pieces and whose final message carries
    the stop reason. `outcome` is the text, or an exception raised on
    entry, as the SDK raises a refused request. `fail_after` raises
    `midway` once that many pieces have been read."""

    def __init__(self, outcome, *, stop_reason="end_turn", midway=None, fail_after=1):
        self._outcome = outcome
        self._stop_reason = stop_reason
        self._midway = midway
        self._fail_after = fail_after

    def __enter__(self):
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self

    def __exit__(self, *exc):
        return False

    @property
    def text_stream(self):
        text = self._outcome
        half = max(1, len(text) // 2)
        for n, piece in enumerate((text[:half], text[half:]), start=1):
            yield piece
            if self._midway is not None and n >= self._fail_after:
                raise self._midway

    def get_final_message(self):
        block = type("Block", (), {"type": "text", "text": self._outcome})()
        return type("Message", (), {"content": [block], "stop_reason": self._stop_reason})()


class _FakeMessages:
    def __init__(self, *, raises: Exception | None = None, text: str = "OK", **stream_kw):
        self._raises = raises
        self._text = text
        self._stream_kw = stream_kw

    def stream(self, **kwargs):
        return _FakeStream(self._raises or self._text, **self._stream_kw)


class _FakeAnthropicClient:
    def __init__(
        self, *, raises: Exception | None = None, text: str = "OK", stream_kw=None, **_kwargs
    ):
        self.messages = _FakeMessages(raises=raises, text=text, **(stream_kw or {}))


def _patch_anthropic(
    monkeypatch, *, raises: Exception | None = None, text: str = "OK", **stream_kw
):
    monkeypatch.setattr(
        anthropic,
        "Anthropic",
        lambda **kwargs: _FakeAnthropicClient(
            raises=raises, text=text, stream_kw=stream_kw, **kwargs
        ),
    )


def _settings(**overrides) -> AISettings:
    defaults = {"provider": "anthropic", "model": "claude-sonnet-4-6", "api_key": "sk-ant-test"}
    defaults.update(overrides)
    return AISettings(**defaults)


# ---------------------------------------------------------------------------
# parse_settings
# ---------------------------------------------------------------------------


def test_parse_settings_defaults_provider_to_anthropic():
    settings = parse_settings({}, {"api_key": "sk-ant-test"})
    assert settings.provider == "anthropic"


def test_parse_settings_unsupported_provider_rejected():
    with pytest.raises(AIConfigError, match="not implemented"):
        parse_settings({"provider": "azure_openai"}, {"api_key": "sk-ant-test"})


def test_parse_settings_missing_api_key_rejected():
    with pytest.raises(AIConfigError, match="API key"):
        parse_settings({}, {})


def test_parse_settings_blank_model_defaults():
    settings = parse_settings({"model": "  "}, {"api_key": "sk-ant-test"})
    assert settings.model == ai_connector._DEFAULT_MODEL


def test_parse_settings_explicit_model_overrides_default():
    settings = parse_settings({"model": "claude-haiku-4-5"}, {"api_key": "sk-ant-test"})
    assert settings.model == "claude-haiku-4-5"


# ---------------------------------------------------------------------------
# run_completion -- success
# ---------------------------------------------------------------------------


def test_run_completion_returns_text(monkeypatch):
    _patch_anthropic(monkeypatch, text="Hello there.")
    result = run_completion(_settings(), "system", "user", 100)
    assert result == "Hello there."


# ---------------------------------------------------------------------------
# run_completion -- exception categorization
# ---------------------------------------------------------------------------


def test_run_completion_authentication_error(monkeypatch):
    _patch_anthropic(
        monkeypatch,
        raises=_status_error(
            anthropic.AuthenticationError, 401, "invalid x-api-key", "authentication_error"
        ),
    )
    with pytest.raises(AIConnectionError, match="401"):
        run_completion(_settings(), "system", "user", 100)


def test_run_completion_permission_denied_error(monkeypatch):
    _patch_anthropic(
        monkeypatch,
        raises=_status_error(
            anthropic.PermissionDeniedError, 403, "not permitted", "permission_error"
        ),
    )
    with pytest.raises(AIConnectionError, match="403"):
        run_completion(_settings(model="claude-opus-9"), "system", "user", 100)


def test_run_completion_rate_limit_error(monkeypatch):
    _patch_anthropic(
        monkeypatch,
        raises=_status_error(anthropic.RateLimitError, 429, "rate limited", "rate_limit_error"),
    )
    with pytest.raises(AIConnectionError, match="429"):
        run_completion(_settings(), "system", "user", 100)


def test_run_completion_not_found_error(monkeypatch):
    _patch_anthropic(
        monkeypatch,
        raises=_status_error(anthropic.NotFoundError, 404, "model not found", "not_found_error"),
    )
    with pytest.raises(AIConnectionError, match="404"):
        run_completion(_settings(model="does-not-exist"), "system", "user", 100)


def test_run_completion_timeout_error(monkeypatch):
    _patch_anthropic(monkeypatch, raises=_connection_error(anthropic.APITimeoutError))
    with pytest.raises(AIConnectionError, match="[Tt]imed out"):
        run_completion(_settings(), "system", "user", 100)


def test_run_completion_connection_error(monkeypatch):
    _patch_anthropic(monkeypatch, raises=_connection_error(message="Connection refused"))
    with pytest.raises(AIConnectionError, match="Could not reach Anthropic"):
        run_completion(_settings(), "system", "user", 100)


def test_run_completion_generic_status_error_is_catchall(monkeypatch):
    """Anything not named individually (e.g. an overload/5xx) still comes
    through as a specific status code + message, not a bare "failed"."""
    _patch_anthropic(
        monkeypatch,
        raises=_status_error(anthropic.APIStatusError, 529, "overloaded", "overloaded_error"),
    )
    with pytest.raises(AIConnectionError, match="529"):
        run_completion(_settings(), "system", "user", 100)


# ---------------------------------------------------------------------------
# run_completion -- the retry count and the timeout are WinGRC's, not the SDK's
# ---------------------------------------------------------------------------


class _SequenceClient:
    """Raises each of `outcomes` in turn (an exception) or returns text (a
    str), counting calls, and records what the client was built with."""

    built_with: dict = {}

    def __init__(self, outcomes, **kwargs):
        _SequenceClient.built_with = kwargs
        self.calls = 0
        outer = self

        class _Messages:
            def stream(self, **_kwargs):
                outcome = outcomes[outer.calls]
                outer.calls += 1
                if isinstance(outcome, _FakeStream):
                    return outcome
                return _FakeStream(outcome)

        self.messages = _Messages()


def _patch_sequence(monkeypatch, outcomes):
    holder = {}

    def _build(**kwargs):
        holder["client"] = _SequenceClient(outcomes, **kwargs)
        return holder["client"]

    monkeypatch.setattr(anthropic, "Anthropic", _build)
    slept: list[float] = []
    monkeypatch.setattr(ai_connector, "_sleep", slept.append)
    return holder, slept


def test_the_retry_policy_is_written_out():
    """Written out, not read from the module: one retry, on 429 and 529 only."""
    assert ai_connector.MAX_RETRIES == 1
    assert ai_connector.RETRY_STATUSES == frozenset({429, 529})


def test_the_sdk_is_built_with_no_retries_and_the_callers_timeout(monkeypatch):
    holder, _ = _patch_sequence(monkeypatch, ["fine"])
    run_completion(_settings(), "system", "user", 100, timeout=300)
    assert _SequenceClient.built_with["max_retries"] == 0
    assert _SequenceClient.built_with["timeout"] == 300


def test_the_default_timeout_is_set_explicitly(monkeypatch):
    _patch_sequence(monkeypatch, ["fine"])
    run_completion(_settings(), "system", "user", 100)
    assert _SequenceClient.built_with["timeout"] == ai_connector.DEFAULT_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "cls,status",
    [(anthropic.RateLimitError, 429), (anthropic.APIStatusError, 529)],
)
def test_a_refusal_before_generating_is_retried_once(monkeypatch, cls, status):
    holder, slept = _patch_sequence(
        monkeypatch, [_status_error(cls, status, "busy"), "second time lucky"]
    )
    assert run_completion(_settings(), "system", "user", 100) == "second time lucky"
    assert holder["client"].calls == 2
    assert len(slept) == 1


@pytest.mark.parametrize(
    "cls,status",
    [(anthropic.RateLimitError, 429), (anthropic.APIStatusError, 529)],
)
def test_a_second_refusal_fails_without_a_third_call(monkeypatch, cls, status):
    holder, _ = _patch_sequence(
        monkeypatch,
        [_status_error(cls, status, "busy"), _status_error(cls, status, "busy"), "never"],
    )
    with pytest.raises(AIConnectionError, match=str(status)):
        run_completion(_settings(), "system", "user", 100)
    assert holder["client"].calls == 2


def test_a_timeout_is_not_retried(monkeypatch):
    holder, slept = _patch_sequence(
        monkeypatch, [_connection_error(anthropic.APITimeoutError), "never"]
    )
    with pytest.raises(AIConnectionError, match="within 300 s"):
        run_completion(_settings(), "system", "user", 100, timeout=300)
    assert holder["client"].calls == 1
    assert slept == []


def test_a_server_error_is_not_retried(monkeypatch):
    holder, _ = _patch_sequence(
        monkeypatch,
        [_status_error(anthropic.InternalServerError, 500, "boom"), "never"],
    )
    with pytest.raises(AIConnectionError, match="500"):
        run_completion(_settings(), "system", "user", 100)
    assert holder["client"].calls == 1


# ---------------------------------------------------------------------------
# run_completion -- streamed: the whole-call limit, a refusal mid-stream, and
# an answer cut off at the output limit (the comment above MAX_RETRIES)
# ---------------------------------------------------------------------------


def test_a_stream_that_keeps_arriving_past_the_limit_times_out(monkeypatch):
    """The SDK's timeout bounds each read, so a stream that never stalls
    would run for ever. The clock here is what stops it."""
    holder, slept = _patch_sequence(monkeypatch, ["a long answer", "never"])
    ticks = iter([0.0, 10.0, 301.0])
    monkeypatch.setattr(ai_connector, "_clock", lambda: next(ticks))
    with pytest.raises(AIConnectionError, match="within 300 s"):
        run_completion(_settings(), "system", "user", 100, timeout=300)
    assert holder["client"].calls == 1, "a timed-out call must not be retried"
    assert slept == []


def test_a_stream_inside_the_limit_is_returned_whole(monkeypatch):
    _patch_sequence(monkeypatch, ["both halves"])
    ticks = iter([0.0, 10.0, 299.0])
    monkeypatch.setattr(ai_connector, "_clock", lambda: next(ticks))
    assert run_completion(_settings(), "system", "user", 100, timeout=300) == "both halves"


@pytest.mark.parametrize(
    "cls,status",
    [(anthropic.RateLimitError, 429), (anthropic.APIStatusError, 529)],
)
def test_a_refusal_after_text_has_arrived_is_not_retried(monkeypatch, cls, status):
    """Mid-stream the call has been generating, and so billed: the one
    retry is for a refusal before anything was generated."""
    midway = _FakeStream("partial answer", midway=_status_error(cls, status, "busy"))
    holder, slept = _patch_sequence(monkeypatch, [midway, "never"])
    with pytest.raises(AIConnectionError, match=str(status)):
        run_completion(_settings(), "system", "user", 100)
    assert holder["client"].calls == 1
    assert slept == []


def test_an_answer_cut_off_at_the_output_limit_fails_saying_so(monkeypatch):
    _patch_anthropic(monkeypatch, text='{"controls": [', stop_reason="max_tokens")
    with pytest.raises(AIConnectionError, match="cut off at the 32,768-token output limit"):
        run_completion(_settings(), "system", "user", 32768)


def test_an_answer_that_ended_on_its_own_is_returned(monkeypatch):
    _patch_anthropic(monkeypatch, text="{}", stop_reason="end_turn")
    assert run_completion(_settings(), "system", "user", 32768) == "{}"


def test_the_connection_test_accepts_a_cut_off_answer(monkeypatch):
    """It asks for ten tokens and needs only an answer."""
    _patch_anthropic(monkeypatch, text="OK, I am", stop_reason="max_tokens")
    result = _test_connection({"provider": "anthropic"}, {"api_key": "sk-ant-test"})
    assert result.ok, result.message


def test_retry_after_is_honoured_within_bounds():
    request = httpx2.Request("POST", _REQUEST_URL)

    def _exc(header):
        response = httpx2.Response(429, request=request, headers=header, json={})
        return anthropic.RateLimitError("busy", response=response, body={})

    assert ai_connector._retry_wait(_exc({"retry-after": "7"})) == 7.0
    assert ai_connector._retry_wait(_exc({"retry-after": "600"})) == 60.0
    assert ai_connector._retry_wait(_exc({})) == 20.0


# ---------------------------------------------------------------------------
# _test_connection
# ---------------------------------------------------------------------------


def test_test_connection_ok(monkeypatch):
    _patch_anthropic(monkeypatch, text="OK")
    result = _test_connection({"provider": "anthropic"}, {"api_key": "sk-ant-test"})
    assert result.ok, result.message
    assert "claude-sonnet-4-6" in result.message


def test_test_connection_invalid_config_short_circuits_before_any_call(monkeypatch):
    """A missing API key must be rejected by parse_settings before
    anthropic.Anthropic is ever constructed -- patch it to blow up if
    reached, so this test fails loudly if that ordering regresses."""

    def _boom(**_kwargs):
        raise AssertionError("anthropic.Anthropic() should not have been constructed")

    monkeypatch.setattr(anthropic, "Anthropic", _boom)
    result = _test_connection({"provider": "anthropic"}, {})
    assert not result.ok
    assert "API key" in result.message


def test_test_connection_reports_specific_failure(monkeypatch):
    _patch_anthropic(
        monkeypatch,
        raises=_status_error(
            anthropic.AuthenticationError, 401, "invalid x-api-key", "authentication_error"
        ),
    )
    result = _test_connection({"provider": "anthropic"}, {"api_key": "sk-ant-bad"})
    assert not result.ok
    assert "401" in result.message
