import json

import httpx
import pytest

from app.llm import LLMError, Provider, pinned_url, validate_endpoint
from app.schemas import OwnerSettings


def provider(config, handler, **values):
    return Provider(
        config,
        OwnerSettings(base_url="http://127.0.0.1:1234/v1", model="local", **values),
        transport=httpx.MockTransport(handler),
    )


async def test_real_adapter_success_and_supported_fields(config):
    def handler(request):
        data = json.loads(request.content)
        assert data["model"] == "local" and data["messages"][0]["role"] == "user"
        assert "tools" not in data and "temperature" not in data
        assert request.headers["host"] == "127.0.0.1:1234"
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Ответ"}, "finish_reason": "stop"}]}
        )

    p = provider(config, handler, temperature=None)
    assert await p.generate([{"role": "user", "content": "Привет"}]) == "Ответ"


@pytest.mark.parametrize(
    "content,expected",
    [
        ("<|channel>thought\n<channel|>Что случилось? :)", "Что случилось? :)"),
        ("<|channel>thought\nPRIVATE_REASONING\n<channel|>Ответ", "Ответ"),
        (" \r\n<|channel>thought\r\nPRIVATE_REASONING<channel|>\r\nОтвет\n ", "Ответ"),
        ("<channel|>Ответ", "Ответ"),
        ("<|channel>thought\n<channel|><|channel>thought\nsecret<channel|>Ответ", "Ответ"),
        ("Обычный ответ\nс новой строкой", "Обычный ответ\nс новой строкой"),
        ("<b>Ответ</b>", "<b>Ответ</b>"),
        ("Теги: `<|channel>thought` и `<channel|>`.", "Теги: `<|channel>thought` и `<channel|>`."),
    ],
)
async def test_reasoning_channel_is_removed_without_changing_final_answer(config, content, expected):
    p = provider(
        config,
        lambda _: httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        ),
    )
    assert await p.generate([]) == expected


@pytest.mark.parametrize(
    "content",
    [
        "<|channel>thought\nPRIVATE_REASONING",
        "<|channel>thought\n<channel|>",
        "<channel|>   ",
        "<|channel>unknown\nPRIVATE_REASONING<channel|>Ответ",
        "<|channel>thought\n<channel|><|channel>thought\nPRIVATE_REASONING",
    ],
)
@pytest.mark.parametrize("finish_reason", ["stop", "length"])
async def test_incomplete_or_empty_reasoning_response_is_rejected(config, content, finish_reason):
    p = provider(
        config,
        lambda _: httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]},
        ),
    )
    with pytest.raises(LLMError, match="provider_empty_or_oversize_completion") as error:
        await p.generate([])
    assert "PRIVATE_REASONING" not in str(error.value)


async def test_separate_reasoning_content_is_not_used_as_answer(config):
    p = provider(
        config,
        lambda _: httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "Ответ", "reasoning_content": "PRIVATE_REASONING"},
                        "finish_reason": "stop",
                    }
                ]
            },
        ),
    )
    assert await p.generate([]) == "Ответ"


@pytest.mark.parametrize(
    "status,retryable", [(404, False), (400, False), (401, False), (503, True), (429, True)]
)
async def test_http_errors(config, status, retryable):
    p = provider(config, lambda _: httpx.Response(status, json={"error": "PRIVATE_CONTENT"}))
    with pytest.raises(LLMError) as e:
        await p.generate([])
    assert e.value.retryable == retryable
    assert "PRIVATE_CONTENT" not in str(e.value)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"choices": []},
        {"choices": [{"message": {"content": None}, "finish_reason": "stop"}]},
        {"choices": [{"message": {"content": "x", "tool_calls": [{}]}, "finish_reason": "tool_calls"}]},
    ],
)
async def test_malformed_and_tool_response(config, data):
    with pytest.raises(LLMError):
        await provider(config, lambda _: httpx.Response(200, json=data)).generate([])


async def test_timeout(config):
    def handler(request):
        raise httpx.ReadTimeout("private", request=request)

    with pytest.raises(LLMError, match="provider_timeout"):
        await provider(config, handler).generate([])


async def test_model_list_and_ollama_preset(config):
    p = Provider(
        config,
        OwnerSettings(base_url="http://127.0.0.1:11434/v1", provider="ollama"),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": [{"id": "llama3.2"}]})),
    )
    assert await p.models() == ["llama3.2"]


@pytest.mark.parametrize("wrapper", ["{}", "```json\n{}\n```", "Вот запись: {}", "[{}]"])
async def test_internal_history_record_is_rejected(config, wrapper):
    record = json.dumps({"source_message_id": "private-id", "speaker_id": 111, "quote": "hello"})
    p = provider(
        config,
        lambda _: httpx.Response(
            200, json={"choices": [{"message": {"content": wrapper.format(record)}, "finish_reason": "stop"}]}
        ),
    )
    with pytest.raises(LLMError, match="provider_internal_record"):
        await p.generate([])


async def test_ordinary_json_answer_is_allowed(config):
    content = '{"answer": "Привет"}'
    p = provider(
        config,
        lambda _: httpx.Response(
            200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
        ),
    )
    assert await p.generate([]) == content


async def test_lmstudio_crash_in_http_400_is_retryable_without_exposing_body(config):
    p = provider(
        config,
        lambda _: httpx.Response(
            400, json={"error": "The model has crashed without additional information. PRIVATE_CONTENT"}
        ),
    )
    with pytest.raises(LLMError) as error:
        await p.generate([])
    assert error.value.code == "provider_model_crashed" and error.value.retryable
    assert "PRIVATE_CONTENT" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/v1",
        "http://api:8000/v1",
        "http://127.0.0.1:1234/admin",
        "http://127.0.0.1:1234/v1?x=y",
        "http://secret@127.0.0.1:1234/v1",
    ],
)
def test_ssrf_url_rejected(config, url):
    with pytest.raises(LLMError):
        validate_endpoint(url, config)


async def test_metadata_even_when_allowlisted(config):
    config.llm_allowed_origins = "http://169.254.169.254:80"
    with pytest.raises(LLMError, match="unsafe"):
        await pinned_url("http://169.254.169.254/v1/models")


async def test_no_redirect_following(config):
    with pytest.raises(LLMError, match="redirect"):
        await provider(
            config, lambda _: httpx.Response(302, headers={"Location": "http://169.254.169.254"})
        ).models()
