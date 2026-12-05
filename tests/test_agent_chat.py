from bron.llm.gateway import LLMResponse
from scripts import agent_chat


def test_format_metrics_sums_every_successful_model_call_in_turn():
    calls = [
        LLMResponse(content="", tool_calls=[], model="primary", prompt_tokens=10, completion_tokens=2),
        LLMResponse(content="", tool_calls=[], model="fallback", prompt_tokens=20, completion_tokens=3),
    ]
    assert agent_chat.format_metrics(calls, 1.25, 0.019) == (
        "1.250 с, 0.0190 ₽, prompt_tokens=30, completion_tokens=5, models=primary,fallback"
    )


def test_format_metrics_marks_absent_model_response():
    assert agent_chat.format_metrics([], 2, 0).endswith("prompt_tokens=0, completion_tokens=0, models=-")
