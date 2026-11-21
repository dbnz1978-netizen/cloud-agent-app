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


def test_security_rules_reserve_workspace_queue_and_app_published_instruction_mirror():
    security = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SECURITY_RULES_RU.md")
    assert "Рабочий GitHub-репозиторий выбранного потока" in security
    assert "bootstrap/package/CHATGPT_INSTRUCTIONS/" in security
    assert "ChatGPT имеет право только читать" in security
    assert "Не запускай общую синхронизацию всего" in security
    assert "dbnz1978-netizen/chatgpt-cloud-agent" not in security


def test_php_handler_prompt_requires_the_injected_site_root_contract():
    prompt = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CHATGPT_CLOUD_AGENT_PROMPT_RU.md")
    assert "DCH_SITE_ROOT" in prompt
    assert "dirname(__DIR__)" in prompt
    assert "sbx.files_v2.capabilities()" in prompt


def test_prompt_supports_adaptive_retries_and_authorized_alternative_methods():
    prompt = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CHATGPT_CLOUD_AGENT_PROMPT_RU.md")
    assert "Гибкое восстановление и альтернативные способы" in prompt
    assert "Жёсткого лимита в две попытки нет" in prompt
    assert "HTTP 401/403" in prompt
    assert "официальный и документированный способ" in prompt
    assert "явный policy/safety refusal" in prompt.lower()
    assert "Перекрёстная проверка инструментов при блокировке" in prompt
    assert "Python недоступен" in prompt
    assert "JSON-диспетчер или коннектор не поддерживает" in prompt
    assert "менять инструмент только для получения результата" in prompt
    assert "Path.resolve()" in prompt
    assert "open_basedir" in prompt
    assert "повторно прочитай каждый ожидаемый файл" in prompt


def test_site_context_uses_dynamic_path_scope_and_excludes_database_config():
    context = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SITE_PROJECT_CONTEXT_RU.md")
    assert "не переноси списки разрешённых путей" in context
    assert "config/db.php" in context
    assert "не включай его в копирование" in context
    assert "sbx.files_v2.walk_all()" in context
    assert "scan_truncated=true" in context
    assert "DCH_SITE_ROOT" in context
    assert "assets/auth-original/**" not in context
    assert "templates/auth-original-page.php" not in context


def test_cloud_agent_prompt_prefers_json_task_v3_and_keeps_python_fallback():
    protocol = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CLOUD_AGENT_PROTOCOL_RU.md")
    prompt = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CHATGPT_CLOUD_AGENT_PROMPT_RU.md")
    assert 'schema: "chat-cloud-job/v3"' in protocol
    assert 'operation: "task"' in protocol
    assert 'operation: "python"' in protocol
    assert "JSON прежде Python" in prompt
    assert "не исполняет Python-код, переданный внутри JSON" in read(
        "bootstrap/package/CHATGPT_INSTRUCTIONS/SANDBOX_CAPABILITIES_RU.md"
    )


def test_sandbox_capabilities_does_not_claim_universal_execution():
    capabilities = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SANDBOX_CAPABILITIES_RU.md")
    assert "умеет абсолютно всё" in capabilities
    assert "importlib.util.find_spec" in capabilities
    assert "не полноценным рабочим столом" not in capabilities.lower() or "полноценный удалённый рабочий стол" in capabilities.lower()

def test_cloud_agent_has_standalone_mode_without_openai_runtime_dependency():
    prompt = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CHATGPT_CLOUD_AGENT_PROMPT_RU.md")
    security = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SECURITY_RULES_RU.md")
    start = read("bootstrap/package/CHATGPT_INSTRUCTIONS/START_HERE.md")
    assert "Режим A — самостоятельный Cloud Agent без OpenAI" in prompt
    assert "не должно проверять одобрение задач OpenAI" in security
    assert "не нужен OpenAI, ChatGPT или доступ к OpenAI API" in start
    assert "это ограничение текущего управляющего канала" in prompt


def test_standalone_runtime_is_separate_from_chatgpt_policy_decisions():
    security = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SECURITY_RULES_RU.md")
    site = read("bootstrap/package/CHATGPT_INSTRUCTIONS/SITE_PROJECT_CONTEXT_RU.md")
    assert "не являются runtime-проверкой автономного приложения" in security
    assert "локальная работа не должна зависеть от решения OpenAI" in site



def test_site_file_delete_verification_treats_file_not_found_as_expected_postcondition():
    protocol = read("bootstrap/package/CHATGPT_INSTRUCTIONS/CLOUD_AGENT_PROTOCOL_RU.md")
    assert "Удаление файлов и подтверждение результата" in protocol
    assert "error_code=file_not_found" in protocol
    assert "sbx.SbxFileNotFoundError" in protocol
    assert "ожидаемое отсутствие" in protocol
    assert "list_all(parent_dir)" in protocol
