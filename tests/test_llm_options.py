"""Per-call options of `llm.complete` (reply cap, context size) and the cut-off flag of `llm.complete_reply`."""

from __future__ import annotations

import inspect
import io
import json
import urllib.error

import pytest

from nexusvox import llm
from nexusvox.config import LlmConfig
from nexusvox.llm import LlmError, LlmOptions, complete, complete_reply

OLLAMA = LlmConfig(url="http://o:1", protocol="ollama", model="m", keep_alive="0")
OPENAI = LlmConfig(url="http://o:1/v1", protocol="openai", model="m")


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _Capture:
    """Stands in for `urlopen`: records every request body, answers (or raises) the queued answers in order."""

    def __init__(self, *answers):
        self.answers, self.bodies = list(answers), []

    def __call__(self, request, timeout=None):
        self.bodies.append(json.loads(request.data))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return _Resp(json.dumps(answer).encode())


def _ollama(text="ok", **extra):
    return {"message": {"content": text}, **extra}


def _chat(text="ok", finish_reason="stop"):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish_reason}]}


def _refusal(code: int, message: str) -> urllib.error.HTTPError:
    body = io.BytesIO(json.dumps({"error": {"message": message}}).encode())
    return urllib.error.HTTPError("http://o:1/v1/chat/completions", code, "x", {}, body)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _forget_rejections():
    llm._NO_THINKING_REJECTED.clear()
    llm._MAX_COMPLETION_TOKENS.clear()
    yield
    llm._NO_THINKING_REJECTED.clear()
    llm._MAX_COMPLETION_TOKENS.clear()


def _serve(monkeypatch, *answers) -> _Capture:
    server = _Capture(*answers)
    monkeypatch.setattr(llm.urllib.request, "urlopen", server)
    return server


# -- the request body ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("config", [OLLAMA, OPENAI], ids=["ollama", "openai"])
@pytest.mark.parametrize("options", [None, LlmOptions()], ids=["none", "empty"])
def test_no_options_send_the_request_of_today(monkeypatch, config, options):
    server = _serve(monkeypatch, _ollama() if config.protocol == "ollama" else _chat())
    assert complete(config, "s", "u", options) == "ok"
    assert server.bodies[0] == llm._request(config, "s", "u")[1]


def test_ollama_gets_num_predict_and_num_ctx_next_to_the_temperature(monkeypatch):
    server = _serve(monkeypatch, _ollama())
    complete(OLLAMA, "s", "u", LlmOptions(max_tokens=64, num_ctx=2048))
    assert server.bodies[0]["options"] == {"temperature": 0.2, "num_predict": 64, "num_ctx": 2048}


def test_ollama_sends_only_what_is_set(monkeypatch):
    server = _serve(monkeypatch, _ollama(), _ollama())
    complete(OLLAMA, "s", "u", LlmOptions(max_tokens=64))
    complete(OLLAMA, "s", "u", LlmOptions(num_ctx=4096))
    assert server.bodies[0]["options"] == {"temperature": 0.2, "num_predict": 64}
    assert server.bodies[1]["options"] == {"temperature": 0.2, "num_ctx": 4096}


def test_an_openai_server_gets_max_tokens_and_no_context_size(monkeypatch):
    server = _serve(monkeypatch, _chat())
    complete(OPENAI, "s", "u", LlmOptions(max_tokens=64, num_ctx=2048))
    body = server.bodies[0]
    assert body["max_tokens"] == 64
    assert "num_ctx" not in body and "options" not in body and "max_completion_tokens" not in body


def test_a_context_size_alone_changes_nothing_on_an_openai_server(monkeypatch):
    server = _serve(monkeypatch, _chat())
    complete(OPENAI, "s", "u", LlmOptions(num_ctx=2048))
    assert server.bodies[0] == llm._request(OPENAI, "s", "u")[1]


def test_the_options_work_with_a_kept_loaded_model(monkeypatch):
    # The default keep_alive goes through the pin bookkeeping before the request; the body must carry the options.
    monkeypatch.setattr(llm, "_note_pinned", lambda config: None)
    server = _serve(monkeypatch, _ollama())
    complete(LlmConfig(url="http://o:1", protocol="ollama", model="m"), "s", "u", LlmOptions(max_tokens=8))
    assert server.bodies[0]["options"]["num_predict"] == 8 and server.bodies[0]["keep_alive"] == "60m"


@pytest.mark.parametrize("bad", [0, -1, 1.5, "5", True])
def test_an_unusable_option_value_is_refused(bad):
    with pytest.raises(ValueError, match="max_tokens"):
        LlmOptions(max_tokens=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="num_ctx"):
        LlmOptions(num_ctx=bad)  # type: ignore[arg-type]


def test_request_keeps_its_three_arguments_and_a_wrapper_of_it_still_works(monkeypatch):
    # The Pro extension wraps `_request(config, system, user)`: a fourth argument would break every LLM call.
    assert list(inspect.signature(llm._request).parameters) == ["config", "system", "user"]
    real = llm._request
    seen = []

    def wrapper(config, system, user):
        seen.append((system, user))
        return real(config, system, user)

    monkeypatch.setattr(llm, "_request", wrapper)
    server = _serve(monkeypatch, _ollama())
    complete(OLLAMA, "s", "u", LlmOptions(max_tokens=8))
    assert seen == [("s", "u")] and server.bodies[0]["options"]["num_predict"] == 8


# -- max_tokens refused by a newer OpenAI model --------------------------------------------------------------------
def test_a_400_that_names_max_tokens_is_asked_again_as_max_completion_tokens_and_remembered(monkeypatch):
    refuse = _refusal(400, "Unsupported parameter: 'max_tokens' is not supported. Use 'max_completion_tokens'.")
    server = _serve(monkeypatch, refuse, _chat("first"), _chat("second"))
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=64)) == "first"
    assert server.bodies[0]["max_tokens"] == 64
    assert server.bodies[1]["max_completion_tokens"] == 64 and "max_tokens" not in server.bodies[1]
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=32)) == "second"
    assert server.bodies[2]["max_completion_tokens"] == 32 and "max_tokens" not in server.bodies[2]  # not asked twice


def test_a_400_that_does_not_name_max_tokens_is_not_retried(monkeypatch):
    server = _serve(monkeypatch, _refusal(400, "the request exceeds the available context size"))
    with pytest.raises(LlmError):
        complete(OPENAI, "s", "u", LlmOptions(max_tokens=64))
    assert len(server.bodies) == 1 and not llm._MAX_COMPLETION_TOKENS


def test_only_a_400_counts_for_max_tokens(monkeypatch):
    server = _serve(monkeypatch, _refusal(422, "max_tokens is not allowed"))
    with pytest.raises(LlmError):
        complete(OPENAI, "s", "u", LlmOptions(max_tokens=64))
    assert len(server.bodies) == 1


def test_a_request_without_a_cap_is_never_retried_for_max_tokens(monkeypatch):
    server = _serve(monkeypatch, _refusal(400, "max_tokens is not allowed"))
    with pytest.raises(LlmError):
        complete(OPENAI, "s", "u")
    assert len(server.bodies) == 1


def test_a_second_refusal_of_the_same_field_is_not_retried_again(monkeypatch):
    refuse = _refusal(400, "max_tokens is not allowed")
    server = _serve(monkeypatch, refuse, _refusal(400, "max_tokens is not allowed"), _chat())
    with pytest.raises(LlmError):
        complete(OPENAI, "s", "u", LlmOptions(max_tokens=64))
    assert len(server.bodies) == 2


def test_ollama_is_never_retried_on_a_400(monkeypatch):
    server = _serve(monkeypatch, _refusal(400, "max_tokens num_predict"), _ollama())
    with pytest.raises(LlmError):
        complete(OLLAMA, "s", "u", LlmOptions(max_tokens=64))
    assert len(server.bodies) == 1


# -- the retry for the thinking flag passes the options too -----------------------------------------------------
def test_the_retry_without_the_thinking_flag_keeps_the_options(monkeypatch):
    refuse = _refusal(400, "Unrecognized request argument supplied: chat_template_kwargs")
    server = _serve(monkeypatch, refuse, _chat("fine"))
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=64)) == "fine"
    assert "chat_template_kwargs" in server.bodies[0] and "chat_template_kwargs" not in server.bodies[1]
    assert server.bodies[0]["max_tokens"] == server.bodies[1]["max_tokens"] == 64


def test_a_server_that_refuses_both_fields_is_asked_a_third_time(monkeypatch):
    server = _serve(
        monkeypatch,
        _refusal(400, "unknown field chat_template_kwargs"),
        _refusal(400, "Unsupported parameter: 'max_tokens'"),
        _chat("fine"),
    )
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=64)) == "fine"
    assert "chat_template_kwargs" not in server.bodies[2]
    assert server.bodies[2]["max_completion_tokens"] == 64 and "max_tokens" not in server.bodies[2]


# -- a reply that was cut off ------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("config", "answer", "cut"),
    [
        (OLLAMA, _ollama("part", done_reason="length"), True),
        (OLLAMA, _ollama("whole", done_reason="stop"), False),
        (OLLAMA, _ollama("whole"), False),
        (OPENAI, _chat("part", "length"), True),
        (OPENAI, _chat("whole", "stop"), False),
        (OPENAI, {"choices": [{"message": {"content": "whole"}}]}, False),
    ],
    ids=["ollama-cut", "ollama-stop", "ollama-bare", "openai-cut", "openai-stop", "openai-bare"],
)
def test_a_caller_can_tell_that_the_reply_was_cut_off(monkeypatch, config, answer, cut):
    _serve(monkeypatch, answer)
    reply = complete_reply(config, "s", "u", LlmOptions(max_tokens=2))
    assert (reply.text, reply.truncated) == (answer_text(answer), cut)


def answer_text(answer: dict) -> str:
    return answer["message"]["content"] if "message" in answer else answer["choices"][0]["message"]["content"]


def test_complete_still_returns_the_text_of_a_cut_reply(monkeypatch):
    _serve(monkeypatch, _ollama("part", done_reason="length"))
    assert complete(OLLAMA, "s", "u", LlmOptions(max_tokens=2)) == "part"


def test_a_cut_reply_with_no_text_is_still_an_error(monkeypatch):
    _serve(monkeypatch, _ollama("  ", done_reason="length"))
    with pytest.raises(LlmError, match="no text"):
        complete_reply(OLLAMA, "s", "u", LlmOptions(max_tokens=2))


# -- a refusal of the value is no refusal of the field --------------------------------------------------------------
@pytest.mark.parametrize(
    "message",
    [
        "'max_tokens' is too large: 4096. This model's maximum context length is 2048 tokens",
        "max_tokens exceeds the context length of the model",
    ],
)
def test_a_400_about_the_value_of_max_tokens_is_no_refusal_of_the_field(monkeypatch, message):
    server = _serve(monkeypatch, _refusal(400, message), _chat("later"))
    with pytest.raises(LlmError):
        complete(OPENAI, "s", "u", LlmOptions(max_tokens=4096))
    assert len(server.bodies) == 1 and not llm._MAX_COMPLETION_TOKENS
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=64)) == "later"
    assert server.bodies[1]["max_tokens"] == 64  # still under the old name


def test_the_other_name_is_remembered_only_after_the_retry_worked(monkeypatch):
    refuse = _refusal(400, "Unsupported parameter: 'max_tokens'")
    server = _serve(monkeypatch, refuse, _refusal(400, "the request exceeds the context size"), _chat("next"))
    with pytest.raises(LlmError):
        complete(OPENAI, "s", "u", LlmOptions(max_tokens=64))
    assert not llm._MAX_COMPLETION_TOKENS
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=64)) == "next"
    assert "max_tokens" in server.bodies[2]


def test_the_choice_is_per_model_not_per_address(monkeypatch):
    # One gateway serves a main model that wants max_completion_tokens and a fast one that only knows max_tokens.
    main = LlmConfig(url="http://gw:1/v1", protocol="openai", model="main")
    fast = LlmConfig(url="http://gw:1/v1", protocol="openai", model="fast")
    refuse = _refusal(400, "Unsupported parameter: 'max_tokens' is not supported with this model")
    server = _serve(monkeypatch, refuse, _chat("a"), _chat("b"), _chat("c"))
    complete(main, "s", "u", LlmOptions(max_tokens=64))
    complete(fast, "s", "u", LlmOptions(max_tokens=64))
    complete(main, "s", "u", LlmOptions(max_tokens=64))
    assert server.bodies[1]["max_completion_tokens"] == 64
    assert server.bodies[2]["max_tokens"] == 64 and "max_completion_tokens" not in server.bodies[2]
    assert server.bodies[3]["max_completion_tokens"] == 64 and "max_tokens" not in server.bodies[3]


def test_a_server_that_refuses_max_completion_tokens_goes_back_to_max_tokens(monkeypatch):
    llm._MAX_COMPLETION_TOKENS.add(llm.model_key(OPENAI))
    refuse = _refusal(400, "Unrecognized request argument supplied: max_completion_tokens")
    server = _serve(monkeypatch, refuse, _chat("fine"), _chat("again"))
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=64)) == "fine"
    assert "max_completion_tokens" in server.bodies[0]
    assert server.bodies[1]["max_tokens"] == 64 and "max_completion_tokens" not in server.bodies[1]
    assert not llm._MAX_COMPLETION_TOKENS
    assert complete(OPENAI, "s", "u", LlmOptions(max_tokens=64)) == "again"
    assert "max_tokens" in server.bodies[2]


# -- a cap that stops a reasoning model inside its thinking --------------------------------------------------------
def test_a_reply_cut_off_inside_the_thinking_is_no_answer(monkeypatch):
    _serve(monkeypatch, _chat("<think>Okay, the user wants me to", "length"))
    with pytest.raises(LlmError, match="thinking"):
        complete(OPENAI, "s", "u", LlmOptions(max_tokens=8))


def test_a_cut_reply_after_a_finished_thinking_is_still_returned_flagged(monkeypatch):
    _serve(monkeypatch, _chat("<think>hmm</think>The answer is", "length"))
    reply = complete_reply(OPENAI, "s", "u", LlmOptions(max_tokens=64))
    assert (reply.text, reply.truncated) == ("The answer is", True)
