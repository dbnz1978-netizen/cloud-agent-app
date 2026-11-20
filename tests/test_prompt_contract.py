from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_main_prompt_requires_waiting_for_terminal_cloud_agent_result():
    prompt = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CHATGPT_CLOUD_AGENT_PROMPT_RU.md")
    assert "Обязательное ожидание результата Cloud Agent" in prompt
    assert "Не завершай ответ сразу после отправки задания" in prompt
    assert "не создавай дубликат" in prompt.lower()


def test_site_context_routes_natural_site_requests_through_php_handler():
    context = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SITE_PROJECT_CONTEXT_RU.md")
    assert "приоритетный распознаватель намерения" in context.lower()
    assert "PHP-обработчик" in context
    assert "Не начинай такое задание с публичного веб-поиска" in context


def test_main_prompt_documents_newline_and_escape_sequence_rules():
    prompt = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CHATGPT_CLOUD_AGENT_PROMPT_RU.md")
    assert "параметра `newline`" in prompt
    assert "invalid escape sequence" in prompt
    assert "raw-строки" in prompt


def test_security_rules_reserve_runtime_queue_repository():
    security = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SECURITY_RULES_RU.md")
    assert "dbnz1978-netizen/chatgpt-cloud-agent" in security
    assert "runtime-репозитори" in security


def test_php_handler_prompt_requires_the_injected_site_root_contract():
    prompt = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CHATGPT_CLOUD_AGENT_PROMPT_RU.md")
    assert "DCH_SITE_ROOT" in prompt
    assert "не используй `dirname(__DIR__)`" in prompt
    assert "sbx.files_v2.capabilities()" in prompt
