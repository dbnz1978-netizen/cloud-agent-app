from pathlib import Path

from app.ui.theme import THEMES, stylesheet


def test_both_fluent_themes_define_complete_tokens():
    required = {
        "window", "surface", "surface_alt", "sidebar", "text", "muted",
        "border", "accent", "accent_hover", "accent_soft", "success",
        "success_soft", "warning", "warning_soft", "danger", "input",
        "selection", "shadow",
    }
    assert set(THEMES) == {"light", "dark"}
    for theme in THEMES.values():
        assert required <= set(theme)
        assert all(isinstance(theme[key], str) and theme[key] for key in required)


def test_stylesheet_contains_fluent_desktop_surfaces_and_controls():
    for name in ("light", "dark"):
        qss = stylesheet(name)
        assert "QWidget#Sidebar" in qss
        assert "QFrame#Card" in qss
        assert "QPushButton[nav=\"true\"]:checked" in qss
        assert "QSlider::handle:horizontal" in qss
        assert "QLineEdit:focus" in qss


def test_main_window_keeps_core_actions_and_adds_navigation_theme_toggle():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    required = [
        "class MainWindow(QMainWindow):", "QStackedWidget", "QButtonGroup",
        "def toggle_theme", "def toggle_pause", "self._build_streams_page()",
        "def open_settings", "def open_log", "def shutdown_agent",
        "self.nav_group.idClicked.connect(self._navigate)",
        "self.theme_button.clicked.connect(self.toggle_theme)",
    ]
    for item in required:
        assert item in source


def test_connection_configuration_is_only_available_under_streams():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    assert '("Подключение", "sync")' not in main
    assert "class SettingsDialog" not in main
    assert "class StreamEditDialog" in streams
    assert "class PollIntervalSlider" not in streams
    assert "self._dialog(primary=True)" not in streams
    assert "class StreamRepositoryVerifyThread(QThread):" in streams
    assert '("Потоки", "streams")' in main


def test_appearance_theme_is_persisted_in_default_config():
    source = (Path(__file__).resolve().parents[1] / "app" / "core" / "config.py").read_text(encoding="utf-8")
    assert '"appearance": {' in source
    assert '"theme": "light"' in source


def test_sandbox_page_removed_and_voice_settings_are_inline_and_persisted():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert '("Песочница", "▣")' not in source
    assert "self._build_sandbox_page()" not in source
    for item in [
        "self.voice_event_controls",
        "self.voice_volume_slider",
        "self.voice_rate_slider",
        "self.voice_test_button.clicked.connect(self._test_voice_settings)",
        "self.voice_save_button.clicked.connect(self._save_voice_settings)",
        'self.config.save({"speech": values})',
    ]:
        assert item in source


def test_github_and_optional_hosting_fields_live_in_stream_editor():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    assert "class StreamRepositoryVerifyThread(QThread):" in streams
    assert "self.token_input" in streams
    assert "self.repository_input" in streams
    assert "self.site_input" in streams
    assert "self.site_key_input" in streams
    assert 'repository = "" if create_repository else validate_repository(self.repository_input.text(), allow_empty=False)' in streams
    assert "Необязательно — https://example.ru" in streams
    assert "Необязательно — единый ключ из updater.php" in streams
    assert "if not site_domain:" in streams
    assert 'site_url = f"https://{key_domain}"' in streams
    assert "class SettingsDialog" not in main
    assert "def _build_github_page" not in main
    assert "def _save_github_connection" not in main


def test_workspace_sync_runs_in_background_from_streams_page():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    assert "class WorkspaceSyncThread(QThread):" in main
    assert "self.streams_page.syncRequested.connect(self._start_workspace_sync)" not in main
    assert "def _start_workspace_sync(self) -> None:" in main
    assert "worker = WorkspaceSyncThread(cloud_cfg, primary_token, self)" in main
    assert "worker.start()" in main
    assert "syncRequested" not in streams
    assert "Синхронизировать рабочие репозитории" not in streams
    assert "self._start_workspace_sync()" in main

def test_updater_page_uses_app_managed_readonly_credentials_and_mandatory_startup_gate():
    root = Path(__file__).resolve().parents[1]
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")
    updater_settings = (root / "app" / "updater" / "settings.py").read_text(encoding="utf-8")
    updater_client = (root / "app" / "updater" / "client.py").read_text(encoding="utf-8")
    updater_manifest = (root / "app" / "updater" / "manifest.py").read_text(encoding="utf-8")
    config_source = (root / "app" / "core" / "config.py").read_text(encoding="utf-8")
    icon_source = (root / "app" / "ui" / "icons" / "update.svg").read_text(encoding="utf-8")
    assert '("Обновление", "update")' in main_source
    assert "def _startup_update_gate(app: QApplication, config: ConfigStore) -> bool:" in main_source
    assert "if not _startup_update_gate(app, config):" in main_source
    assert "QTimer.singleShot(3500, lambda: self.check_for_updates(silent=True))" not in main_source
    assert "result.update_required" in main_source
    assert "minimum_version" in updater_manifest
    assert "self.update_auto_timer.setInterval(updater_settings.UPDATE_CHECK_INTERVAL_MS)" in main_source
    assert "QMessageBox.question(" in main_source
    assert "self._update_download_thread.finished.connect(self._on_update_download_thread_finished)" not in main_source
    assert "self._on_update_download_thread_finished" in main_source
    assert "UPDATE_REPOSITORY = \"dbnz1978-netizen/cloud-agent-app\"" in updater_settings
    assert "TRUSTED_ED25519_PUBLIC_KEY_B64" not in updater_settings
    assert "UPDATE_ACCESS_TOKEN" not in updater_settings
    assert not (root / "app" / "updater" / "embedded.py").exists()
    assert "parse_manifest(document)" in updater_client
    assert "Ed25519" not in updater_manifest
    assert "self.update_token_input = QLineEdit()" in main_source
    assert "self.update_token_check_button.clicked.connect(self._verify_update_access_token)" in main_source
    assert "self.update_token_save_button.clicked.connect(self._save_update_access_token)" in main_source
    assert "protect_secret(token)" in main_source
    assert "unprotect_secret(encrypted)" in main_source
    assert '"updates": {' in config_source and '"access_token_enc": ""' in config_source
    assert "M12 3v11" in icon_source and 'stroke="#3978E8"' in icon_source
    assert "token_enc" not in updater_settings


def test_event_log_is_cleared_only_after_single_instance_lock_is_owned():
    root = Path(__file__).resolve().parents[1]
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")
    agent_source = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    assert main_source.index("if not lock.tryLock(0):") < main_source.index("configure_logging(clear_existing=True)")
    assert "LOG_PATH.write_text(\"\", encoding=\"utf-8\")" in agent_source
    assert '"cloud_agent_crash.log"' in main_source


def test_long_running_local_jobs_publish_phases_and_show_global_spinner():
    root = Path(__file__).resolve().parents[1]
    agent_source = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")
    for phase in ("получение входных файлов", "запуск локального сценария", "сбор и передача результатов в хранилище", "публикация отчёта и подтверждения завершения"):
        assert phase in agent_source
    assert "self._agent_job_busy = True" in main_source
    assert "self._agent_job_busy = False" in main_source
    assert "self._agent_job_busy or" in main_source or "or self._agent_job_busy" in main_source
    assert 'self.activity_line = TopActivityLine(self.theme)' in main_source
    assert "indicator.set_active(busy)" in main_source
    assert "self.operation_label" not in main_source
    assert "self.operation_dot" not in main_source
    assert "self.operation_banner.setVisible(busy)" not in main_source


def test_poll_interval_and_worker_count_are_fixed_and_automatic():
    root = Path(__file__).resolve().parents[1]
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    agent = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    config = (root / "app" / "core" / "config.py").read_text(encoding="utf-8")
    resources = (root / "app" / "cloud_agent" / "resources.py").read_text(encoding="utf-8")
    assert "class PollIntervalSlider" not in streams
    assert "poll_interval_input" not in streams
    assert "worker_slider" not in streams
    assert "risk_ack_input" not in streams
    assert "max_concurrent_jobs" not in streams
    assert "self.poll_seconds = 5" in agent
    assert "self.stop_event.wait(self.poll_seconds)" in agent
    assert "calculate_auto_worker_limit" in agent
    assert "MAX_EXECUTOR_WORKERS" in resources
    assert 'cloud["poll_seconds"] = 5' in config
    assert 'cloud.pop("max_concurrent_jobs", None)' in config
    assert 'data.setdefault("sandbox", {})["risk_acknowledged"] = True' in config


def test_instructions_are_automatic_but_not_exposed_as_a_navigation_page():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert '("Инструкции", "instructions")' not in source
    assert "self._build_instructions_page()" not in source
    assert "def _build_instructions_page(" not in source
    assert "instructions_card" not in source
    assert "instructions_button" not in source
    assert "self.instructions_auto_timer.timeout.connect(lambda: self.sync_instructions(silent=True))" in source
    assert "QTimer.singleShot(4300, lambda: self.sync_instructions(silent=True))" in source
    assert "def _publish_cached_instructions(" in source


def test_overview_has_confirmed_statistics_reset_and_agent_shares_counter_instance():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    stats = (root / "app" / "core" / "statistics.py").read_text(encoding="utf-8")
    agent = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    assert 'QPushButton("Сбросить статистику")' in main
    assert "def _reset_statistics(" in main
    assert "self.statistics.reset()" in main
    assert "statistics=self.statistics" in main
    assert "self.statistics = statistics or AgentStatistics()" in agent
    assert "def reset(self)" in stats


def test_streams_expose_repository_sizes_and_protected_completed_cleanup():
    root = Path(__file__).resolve().parents[1]
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    locks = (root / "app" / "cloud_agent" / "repository_locks.py").read_text(encoding="utf-8")
    maintenance = (root / "app" / "cloud_agent" / "repository_maintenance.py").read_text(encoding="utf-8")
    agent = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    assert "Обновить размеры хранилищ" in streams
    assert "Очистить поток" in streams
    assert "build_stream_cleanup_plan" in streams
    assert "read_stream_job_owners" in streams
    assert "active_job_ids" in streams
    assert "expected_head_sha=head" in streams
    assert "repository_write_lock" in streams
    assert 'f"inbox/{marker}"' in maintenance and 'f"running/{marker}"' in maintenance
    assert "repository_write_lock(repository, branch)" in agent
    assert "_repository_locks.setdefault" in locks


def test_overview_displays_persistent_operation_statistics():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    stats_source = (root / "app" / "core" / "statistics.py").read_text(encoding="utf-8")
    assert "Заданий принято" in source
    assert "Отчётов отправлено" in source
    assert "Ошибок" in source
    assert "self.statistics.snapshot()" in source
    assert "os.replace(temporary, self.path)" in stats_source


def test_voice_slider_parent_height_and_padding_prevent_handle_clipping():
    root = Path(__file__).resolve().parents[1]
    theme = (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "QSlider {{ min-height: 46px; padding-top: 10px; padding-bottom: 10px;" in theme
    assert "self.voice_volume_slider.setMinimumHeight(42)" in main
    assert "self.voice_rate_slider.setMinimumHeight(42)" in main


def test_build_outputs_to_sibling_portable_folder_and_preserves_user_state():
    root = Path(__file__).resolve().parents[1]
    build = (root / "build.bat").read_text(encoding="utf-8")
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")
    pack = (root / "PACK_PORTABLE.bat").read_text(encoding="utf-8")
    assert "CloudAgent_Portable" in build
    assert "%TEMP%\\CloudAgent_PyInstaller_Dist" in build
    assert "Preserve local config" in build
    assert 'if not exist "%OUT_DIR%\\config.json" if exist "config.json" copy' in build
    assert 'for %%R in (python libs browser)' in build
    assert 'name="CloudAgent_Portable"' in spec
    assert "CloudAgent_Portable.zip" in pack


def test_speech_process_is_attached_to_application_supervisor():
    root = Path(__file__).resolve().parents[1]
    speech = (root / "app" / "core" / "speech.py").read_text(encoding="utf-8")
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "process_supervisor.attach_subprocess(process)" in speech
    assert "SpeechNotifier(config, process_supervisor=process_supervisor)" in main


def test_larger_navigation_and_theme_svg_assets_are_packaged():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")
    for name in ("overview.svg", "agents.svg", "sync.svg", "instructions.svg", "instructions-white.svg", "voice.svg", "logs.svg", "moon.svg", "sun.svg"):
        assert (root / "app" / "ui" / "icons" / name).is_file()
        assert name in spec
    assert "setIconSize(QSize(30, 30))" in main
    assert "PySide6.QtSvg" in spec


def test_poll_interval_control_is_removed_and_runtime_is_fixed_at_five_seconds():
    root = Path(__file__).resolve().parents[1]
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    agent = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    config = (root / "app" / "core" / "config.py").read_text(encoding="utf-8")
    assert "PollIntervalSlider" not in streams
    assert "poll_interval_input" not in streams
    assert "worker_slider" not in streams
    assert "risk_ack_input" not in streams
    assert "self.poll_seconds = 5" in agent
    assert 'cloud["poll_seconds"] = 5' in config


def test_poll_slider_mapping_is_monotonic_and_reaches_both_limits():
    from app.core.config import (
        poll_seconds_to_slider_position, poll_slider_position_to_seconds,
        format_poll_seconds,
    )
    assert poll_seconds_to_slider_position(5) == 0
    assert poll_seconds_to_slider_position(3600) == 500
    assert poll_slider_position_to_seconds(0) == 5
    assert poll_slider_position_to_seconds(500) == 3600
    values = [poll_slider_position_to_seconds(position) for position in range(101)]
    assert values == sorted(values)
    assert all(5 <= value <= 3600 for value in values)
    assert format_poll_seconds(60) == "1 минута"
    assert format_poll_seconds(300) == "5 минут"

def test_stream_list_and_progress_value_use_both_theme_palettes():
    for name in ("light", "dark"):
        qss = stylesheet(name)
        assert "QListWidget#StreamList" in qss
        assert "QListWidget#StreamList::item:selected" in qss
        assert "QLabel#ProgressValue" in qss
        assert "QWidget#ProgressIndicator" in qss
    assert "background: {p['input']}" in (Path(__file__).resolve().parents[1] / "app" / "ui" / "theme.py").read_text(encoding="utf-8")


def test_progress_indicator_displays_values_outside_a_fixed_height_bar():
    root = Path(__file__).resolve().parents[1]
    progress = (root / "app" / "ui" / "progress.py").read_text(encoding="utf-8")
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "class ProgressIndicator(QWidget):" in progress
    assert "self.value_label = QLabel(self)" in progress
    assert "self.progress_bar.setTextVisible(False)" in progress
    assert "super().setFixedHeight(max(22, int(height) + 15))" in progress
    assert "self.progress_bar.hide()" in progress
    hide_method = progress.split("def hide(self)", 1)[1].split("def setVisible", 1)[0]
    assert "self._set_active_visibility(False)" in hide_method
    assert "QWidget.setVisible(self, self._active)" in progress
    assert "self._set_active_visibility(False)" in progress.split("def __init__", 1)[1].split("def setRange", 1)[0]
    assert "from app.ui.progress import FadingLabel, ProgressIndicator, SmoothScrollController, TopActivityLine" in main
    assert "QProgressBar()" not in main
    assert main.count("ProgressIndicator()") >= 2  # connection page was removed


def test_saved_updater_token_is_masked_locked_and_requires_confirmed_removal():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert 'self.update_token_input.setText("••••••••••••")' in source
    assert "self.update_token_input.setEnabled(False)" in source
    assert "self.update_token_save_button.setEnabled(not configured)" in source
    assert 'self.update_token_input.text().strip() if self.update_token_input.isEnabled() else ""' in source
    remove_method = source.split("def _remove_update_access_token", 1)[1].split("def check_for_updates", 1)[0]
    assert "QMessageBox.question(" in remove_method
    assert 'self.update_token_input.clear()' in remove_method


def test_stream_selector_has_a_theme_specific_object_name():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    assert 'self.list_widget.setObjectName("StreamList")' in source
    assert "self.list_widget.setWordWrap(True)" in source

def test_activity_line_is_reserved_at_the_top_edge_and_does_not_shift_the_page():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    progress = (root / "app" / "ui" / "progress.py").read_text(encoding="utf-8")
    assert "self.operation_banner" not in source
    assert "self.operation_label" not in source
    assert "self.operation_dot" not in source
    shell_start = source.index("shell = QWidget(self)")
    shell_end = source.index("self.tray = QSystemTrayIcon", shell_start)
    shell = source[shell_start:shell_end]
    assert 'self.activity_line = TopActivityLine(self.theme)' in shell
    assert shell.index("shell_layout.addWidget(self.activity_line)") < shell.index("content_layout.addWidget(sidebar)")
    assert "main_layout.addWidget(self.activity_line)" not in source
    top_line = progress[progress.index("class TopActivityLine"):progress.index("class ActivityDot")]
    assert "self.setFixedHeight(3)" in top_line
    assert "self._animation.setLoopCount(-1)" in top_line
    assert "self._animation.start()" in top_line and "self._animation.stop()" in top_line
    assert "self.hide()" not in top_line and "self.show()" not in top_line



def test_progress_indicator_hide_collapses_the_complete_widget():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.ui.progress import ProgressIndicator

    app = QApplication.instance() or QApplication([])
    indicator = ProgressIndicator()
    app.processEvents()
    assert indicator.isHidden()
    indicator.show()
    app.processEvents()
    assert not indicator.isHidden()
    indicator.hide()
    app.processEvents()
    assert indicator.isHidden()
    indicator.setVisible(True)
    app.processEvents()
    assert not indicator.isHidden()
    indicator.setVisible(False)
    app.processEvents()
    assert indicator.isHidden()
    app.processEvents()
    assert indicator.isHidden()
    indicator.show()
    app.processEvents()
    assert not indicator.isHidden()
    indicator.hide()


def test_overview_removes_duplicate_executor_line_and_last_state_card():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    progress = (root / "app" / "ui" / "progress.py").read_text(encoding="utf-8")
    overview = main.split("def _build_overview_page", 1)[1].split("def _build_streams_page", 1)[0]
    assert '"Последнее состояние"' not in overview
    assert "overview_activity" not in main
    assert "activity_label" not in main
    assert "self.status_label = FadingLabel(" in overview
    assert "self.status_label.setWordWrap(False)" in overview
    assert "class FadingLabel(QLabel):" in progress
    assert "QLinearGradient" in progress
    assert "self.setToolTip(value)" in progress


def test_navigation_and_primary_instruction_icons_use_requested_colors():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams = (root / "app" / "ui" / "icons" / "streams.svg").read_text(encoding="utf-8")
    instructions = (root / "app" / "ui" / "icons" / "instructions.svg").read_text(encoding="utf-8")
    white_instructions = (root / "app" / "ui" / "icons" / "instructions-white.svg").read_text(encoding="utf-8")
    assert 'stroke="#3978E8"' in streams
    assert 'stroke="#3978E8"' in instructions
    assert 'stroke="#FFFFFF"' in white_instructions
    assert 'resource_path("app", "ui", "icons", "instructions-white.svg")' not in main


def test_activity_dot_has_theme_aware_style():
    root = Path(__file__).resolve().parents[1]
    theme = (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    assert "QWidget#ActivityDot" in theme
    assert "background: {p['accent']}" in theme


def test_vault_page_is_removed_and_agent_editor_contains_secrets_and_local_code_controls():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    agents = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")
    assert '("Хранилище", "vault")' not in main
    assert "self._build_vault_page()" not in main
    assert "def _build_vault_page(" not in main
    assert "Хранилище" not in main.split("NAV_ITEMS = [", 1)[1].split("]", 1)[0]
    assert "Секреты агента — только на этом компьютере" in agents
    assert "protect_secret(secret_value" in agents
    assert 'self.open_code_button = QPushButton("Код")' in agents
    assert "Открыть локальную папку с кодом агента" in agents
    assert "ensure_agent_workspace" in agents
    assert "vault.svg" not in spec


def test_agent_prompt_policy_is_explicit_opt_in_and_uses_live_catalog():
    root = Path(__file__).resolve().parents[1]
    prompt = (root / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS" / "CHATGPT_CLOUD_AGENT_PROMPT_RU.md").read_text(encoding="utf-8")
    protocol = (root / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS" / "CLOUD_AGENT_PROTOCOL_RU.md").read_text(encoding="utf-8")
    assert "Пользовательские агенты — только по прямому запросу" in prompt
    assert "Не запускай и не выбирай их самостоятельно" in prompt
    assert "agents/catalog.json" in prompt
    assert "module_ready: true" in prompt
    assert 'chat-cloud-job/v4' in prompt
    assert "chat-cloud-job/v4" in protocol
    assert 'operation: "agent"' in protocol
    assert "python_code" in protocol



def test_first_run_opens_without_connection_wizard_and_migrates_old_stream_settings():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    assert "class SettingsDialog" not in main
    assert "credentials_ready" not in main
    assert "_prompt_startup_update_token(app, config) or" not in main
    assert "migrate_legacy_secrets" not in main
    assert "def _unlock_portable_vault" in main
    config = (root / "app" / "core" / "config.py").read_text(encoding="utf-8")
    assert "legacy_record_found" in config
    assert 'cloud["repository"] = ""' in config
    assert 'cloud["token_enc"] = ""' in config
    assert "GitHub Token" in streams
    assert "Добавить поток" in streams
    assert "def _save_primary_stream" not in streams


def test_agents_page_has_packaged_icon_and_updates_are_last():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")
    nav = main.split("NAV_ITEMS = [", 1)[1].split("]", 1)[0]
    assert nav.index('("Агенты", "agents")') < nav.index('("Обновление", "update")')
    build_order = main.split("self._build_overview_page()", 1)[1].split("shell_layout.addWidget(sidebar)", 1)[0]
    assert build_order.index("self._build_agents_page()") < build_order.index("self._build_update_page()")
    assert '"agents.svg"' in spec


def test_agent_secret_table_uses_light_and_dark_theme_palette():
    root = Path(__file__).resolve().parents[1]
    agents = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    theme = (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    assert 'secrets_group.setObjectName("AgentSecretsGroup")' in agents
    assert 'self.secrets_table.setObjectName("AgentSecretsTable")' in agents
    assert "QGroupBox#AgentSecretsGroup" in theme
    assert "QTableWidget#AgentSecretsTable" in theme
    assert "{p['surface']}" in theme and "{p['surface_alt']}" in theme and "{p['input']}" in theme


def test_user_facing_agent_editor_copy_has_no_service_or_language_branding():
    root = Path(__file__).resolve().parents[1]
    agents = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    for forbidden in ("Инструкция для ChatGPT", "GitHub", "ChatGPT", "Python", "Питон"):
        assert forbidden not in agents



def test_top_activity_line_uses_a_subtle_idle_track_and_a_looping_active_segment():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    progress = (root / "app" / "ui" / "progress.py").read_text(encoding="utf-8")
    assert "self.operation_label" not in main
    assert "self.operation_dot" not in main
    assert "TopActivityLine" in main
    top_line = progress[progress.index("class TopActivityLine"):progress.index("class ActivityDot")]
    assert "self._background_color" in top_line
    assert "self._track_color if self._active else self._background_color" in top_line
    assert "QPropertyAnimation" in top_line
    assert "self._animation.setLoopCount(-1)" in top_line


def test_agent_secret_block_places_note_before_add_button_and_uses_remove_glyph():
    root = Path(__file__).resolve().parents[1]
    agents = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    note = agents.index('secret_note.setObjectName("PageSubtitle")')
    add = agents.index('add_secret = QPushButton("＋  Добавить секрет")')
    remove = agents.index('button = QPushButton("×")')
    assert note < add < remove
    assert 'button.setToolTip("Удалить секрет")' in agents
    assert 'self.export_button = QPushButton()' in agents
    assert 'self.import_button = QPushButton()' in agents
    assert 'self.set_theme(self.theme)' in agents
    assert 'themed_icon(icon_root / filename, self.theme' in agents
    assert '(self.remove_button, "trash.svg", "danger")' in agents
    assert '(self.export_button, "export.svg", "text")' in agents
    assert '(self.import_button, "import.svg", "text")' in agents
    assert 'self.export_button.setAccessibleName("Экспорт агента")' in agents
    assert 'self.import_button.setAccessibleName("Импорт агента")' in agents




def test_scrollbars_share_a_thin_theme_aware_style_in_both_directions():
    root = Path(__file__).resolve().parents[1]
    theme_source = (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    progress_source = (root / "app" / "ui" / "progress.py").read_text(encoding="utf-8")
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")

    for name in ("light", "dark"):
        qss = stylesheet(name)
        assert "QScrollBar:vertical" in qss
        assert "QScrollBar:horizontal" in qss
        assert "QScrollBar::handle:vertical:hover" in qss
        assert "QScrollBar::handle:horizontal:hover" in qss
        assert "QScrollBar::handle:vertical:pressed" in qss
        assert "QScrollBar::handle:horizontal:pressed" in qss
    assert "class SmoothScrollController(QObject)" in progress_source
    assert 'QPropertyAnimation(bar, b"value", bar)' in progress_source
    assert "QEasingCurve.Type.OutCubic" in progress_source
    assert "app.installEventFilter(smooth_scroll_controller)" in main_source


def test_smooth_scroll_controller_animates_vertical_and_horizontal_wheel_events():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import QAbstractAnimation, QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication, QScrollArea, QWidget
    from app.ui.progress import SmoothScrollController

    app = QApplication.instance() or QApplication([])
    area = QScrollArea()
    area.resize(240, 160)
    content = QWidget()
    content.setFixedSize(620, 820)
    area.setWidget(content)
    area.setWidgetResizable(False)
    area.show()
    app.processEvents()

    controller = SmoothScrollController(app)
    app.installEventFilter(controller)
    viewport = area.viewport()
    position = QPointF(20, 20)
    global_position = QPointF(viewport.mapToGlobal(QPoint(20, 20)))

    vertical_event = QWheelEvent(
        position, global_position, QPoint(0, 0), QPoint(0, -120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.ScrollUpdate, False,
    )
    QApplication.sendEvent(viewport, vertical_event)
    app.processEvents()
    vertical_animation = getattr(area.verticalScrollBar(), "_cloud_agent_wheel_animation", None)
    assert vertical_animation is not None
    assert vertical_animation.state() == QAbstractAnimation.State.Running
    vertical_animation.stop()

    horizontal_event = QWheelEvent(
        position, global_position, QPoint(0, 0), QPoint(0, -120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.ShiftModifier,
        Qt.ScrollPhase.ScrollUpdate, False,
    )
    QApplication.sendEvent(viewport, horizontal_event)
    app.processEvents()
    horizontal_animation = getattr(area.horizontalScrollBar(), "_cloud_agent_wheel_animation", None)
    assert horizontal_animation is not None
    assert horizontal_animation.state() == QAbstractAnimation.State.Running
    horizontal_animation.stop()

    app.removeEventFilter(controller)
    area.close()


def test_stream_page_action_rows_have_breathing_room_and_pixel_scroll_modes():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from app.ui.streams import StreamsPage

    class ConfigStub:
        @staticmethod
        def snapshot():
            return {"cloud_agent": {"streams": []}}

    app = QApplication.instance() or QApplication([])
    page = StreamsPage(ConfigStub())
    assert page.list_widget.minimumHeight() == 190
    assert page.list_widget.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert page.list_widget.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert page.action_panel.layout().contentsMargins().top() >= 6
    assert page.action_panel.layout().spacing() >= 8
    assert page.copy_button.minimumHeight() >= 36
    assert page.add_button.minimumHeight() >= 36
    page.close()


def test_agent_secret_table_is_bounded_and_the_remove_glyph_has_no_outline():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtWidgets import QApplication, QPushButton
    from app.ui.agents import AgentEditDialog

    app = QApplication.instance() or QApplication([])
    profile = {
        "id": "layout-test-agent",
        "name": "Тестовый агент",
        "role": "Проверка интерфейса",
        "description": "",
        "instructions": "",
        "enabled": False,
        "secrets": [{
            "name": "SERVICE_API_KEY",
            "placeholder": "{{SERVICE_API_KEY}}",
            "label": "SERVICE_API_KEY",
            "reference": "",
        }],
    }
    dialog = AgentEditDialog({}, profile)
    table = dialog.secrets_table
    remove_cell = table.cellWidget(0, 3)
    remove_button = remove_cell.findChild(QPushButton, "AgentSecretRemoveButton")
    assert table.maximumHeight() == 300
    assert table.verticalScrollBarPolicy().name == "ScrollBarAsNeeded"
    assert table.horizontalScrollBarPolicy().name == "ScrollBarAsNeeded"
    assert table.columnWidth(0) == 142
    assert table.columnWidth(1) == 154
    assert table.columnWidth(3) == 36
    assert table.rowHeight(0) == 54
    assert remove_button is not None and remove_button.isFlat()
    assert remove_button.width() == 26
    assert "QPushButton#AgentSecretRemoveButton" in stylesheet("light")
    assert "border: 0" in stylesheet("light").split("QPushButton#AgentSecretRemoveButton", 1)[1].split("QPushButton#AgentSecretAddButton", 1)[0]
    dialog.close()


def test_help_controls_are_18px_and_show_the_same_hint_on_click_and_hover():
    root = Path(__file__).resolve().parents[1]
    help_source = (root / "app" / "ui" / "help.py").read_text(encoding="utf-8")
    theme_source = (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    assert "button.setFixedSize(18, 18)" in help_source
    assert "button.setToolTip(help_text)" in help_source
    assert "button.clicked.connect(" in help_source
    assert "QToolTip.showText(" in help_source
    assert "min-width: 18px" in theme_source
    assert "max-width: 18px" in theme_source
    assert "padding: 0; margin: 0;" in theme_source


def test_global_activity_line_is_always_reserved_at_the_top_of_the_application():
    root = Path(__file__).resolve().parents[1]
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")
    progress_source = (root / "app" / "ui" / "progress.py").read_text(encoding="utf-8")
    shell_start = main_source.index('shell = QWidget(self)')
    shell_end = main_source.index('self.tray = QSystemTrayIcon', shell_start)
    shell = main_source[shell_start:shell_end]
    assert "self.activity_line = TopActivityLine(self.theme)" in shell
    assert shell.index("shell_layout.addWidget(self.activity_line)") < shell.index("content_layout.addWidget(sidebar)")
    assert "self.setFixedHeight(3)" in progress_source
    top_line = progress_source[progress_source.index("class TopActivityLine"):progress_source.index("class ActivityDot")]
    assert "self.hide()" not in top_line
    assert "self.show()" not in top_line
    assert 'self._track_color if self._active else self._background_color' in top_line


def test_all_main_pages_and_agent_editor_can_scroll_without_clipping():
    root = Path(__file__).resolve().parents[1]
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")
    agents_source = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    assert "def _scrollable_page(widget: QWidget, parent=None) -> QScrollArea:" in main_source
    assert "QScrollBar:vertical" in (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    assert main_source.count("self.pages.addWidget(_scrollable_page(page, self.pages))") == 4
    assert "self.pages.addWidget(_scrollable_page(self.streams_page, self.pages))" in main_source
    assert "self.pages.addWidget(_scrollable_page(self.agents_page, self.pages))" in main_source
    assert "root.addWidget(scroll, 1)" in agents_source
    assert "body_layout.addWidget(secrets_group)" in agents_source


def test_stream_and_update_token_background_work_are_in_global_activity_state():
    root = Path(__file__).resolve().parents[1]
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams_source = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    for state in ("self._workspace_sync_busy", "self._streams_maintenance_busy", "self._update_token_check_busy"):
        assert state in main_source[main_source.index("def _refresh_global_operation"):main_source.index("def _get_saved_update_access_token")]
    assert "busyChanged = Signal(bool)" in streams_source
    assert "self.busyChanged.emit(busy)" in streams_source
    assert "self.streams_page.busyChanged.connect(self._on_streams_busy_changed)" in main_source


def test_agent_action_toolbar_uses_icon_only_delete_import_export_and_wrapped_rows():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    assert 'self.remove_button = QPushButton()' in source
    assert "standardIcon" not in source
    assert '(self.remove_button, "trash.svg", "danger")' in source
    assert '(self.export_button, "export.svg", "text")' in source
    assert '(self.import_button, "import.svg", "text")' in source
    assert "def set_theme(self, theme: str)" in source
    assert "primary_actions = QHBoxLayout()" in source
    assert "secondary_actions = QHBoxLayout()" in source
    assert 'self.open_code_button = QPushButton("Код")' in source
    assert 'self.copy_button = QPushButton("Инструкция")' in source


def test_voice_events_use_full_width_rows_inside_scrollable_pages():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    start = source.index('events_group = QGroupBox("Какие события озвучивать")')
    end = source.index('card_layout.addWidget(events_group)', start)
    events = source[start:end]
    assert "events_layout = QGridLayout(events_group)" in events
    assert "events_layout.addWidget(control, index if index < 4 else index - 4, 0 if index < 4 else 1)" in events
    assert "events_layout = QVBoxLayout(events_group)" not in events
    assert "self.pages.addWidget(_scrollable_page(page, self.pages))" in source



def test_stream_page_does_not_allow_copy_until_all_instructions_are_verified():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtWidgets import QApplication
    from app.ui.streams import StreamsPage

    class ConfigStub:
        @staticmethod
        def snapshot():
            return {
                "cloud_agent": {
                    "repository": "owner/main-queue",
                    "branch": "main",
                    "streams": [{
                        "id": "stream_demo",
                        "name": "Демо",
                        "repository": "owner/demo-queue",
                        "branch": "main",
                        "enabled": True,
                    }],
                }
            }

    app = QApplication.instance() or QApplication([])
    page = StreamsPage(ConfigStub())
    assert not page.copy_button.isEnabled()

    page.set_instruction_publication_result({
        "instruction_version": "1.2.7",
        "scope_all": True,
        "requested_stream_ids": ["stream_demo"],
        "results": [{
            "stream_id": "stream_demo",
            "status": "published",
            "verified": True,
            "verified_documents": 9,
            "verified_files": 10,
            "expected_files": 10,
            "manifest_verified": True,
        }],
    })
    assert page.copy_button.isEnabled()

    page.set_instruction_publication_pending()
    assert not page.copy_button.isEnabled()

    page.set_instruction_publication_result({
        "results": [{
            "stream_id": "main", "status": "error", "verified": False,
            "error": "Не удалось прочитать START_HERE.md",
        }, {
            "stream_id": "stream_demo", "status": "error", "verified": False,
            "error": "Нет доступа к репозиторию",
        }],
    })
    assert not page.copy_button.isEnabled()
    assert not page.retry_instructions_button.isHidden()

    page.close()


def test_hosted_component_updater_is_optional_and_only_checks_configured_sites():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    bootstrap = (root / "app" / "sandbox" / "bootstrap.py").read_text(encoding="utf-8")
    manager = (root / "app" / "server_components" / "manager.py").read_text(encoding="utf-8")
    assert "def _server_component_targets" in streams
    assert "if hosting_key and domain:" in streams
    assert "if configured == 0:" in streams
    assert "ни в одном потоке не указан ключ хостинга" in streams
    assert "HostingSetupHelpDialog" in streams
    assert "site_key_enc" in streams
    assert "self.updater_input" not in streams
    assert 'target.get("hosting_key")' in manager
    assert 'self._check_handler_api(domain, hosting_key' in manager
    assert "site_key_ref" in bootstrap
    assert "updater_key_ref" not in bootstrap
    assert '("Подключение", "sync")' not in main


def test_overview_progress_indicator_and_status_text_are_horizontally_responsive():
    progress_source = (Path(__file__).resolve().parents[1] / "app" / "ui" / "progress.py").read_text(encoding="utf-8")
    main_source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")

    fading_label = progress_source.split("class FadingLabel", 1)[1].split("class ProgressIndicator", 1)[0]
    progress_indicator = progress_source.split("class ProgressIndicator", 1)[1]
    overview = main_source.split("def _build_overview_page", 1)[1].split("def _build_streams_page", 1)[0]

    assert "def minimumSizeHint(self) -> QSize" in fading_label
    assert "def sizeHint(self) -> QSize" in fading_label
    assert "return QSize(0," in fading_label
    assert "self.setMinimumWidth(0)" in fading_label
    assert "self.setMinimumWidth(0)" in progress_indicator
    assert "self.progress_bar.setMinimumWidth(0)" in progress_indicator
    assert "page.setMinimumWidth(0)" in overview
    assert "hero.setMinimumWidth(0)" in overview
    assert "self.agent_progress.setMinimumWidth(0)" in overview


def test_button_borders_keep_consistent_geometry_in_every_interaction_state():
    for name in ("light", "dark"):
        qss = stylesheet(name)
        base = qss.split("QPushButton {", 1)[1].split("}", 1)[0]
        hover = qss.split("QPushButton:hover {", 1)[1].split("}", 1)[0]
        pressed = qss.split("QPushButton:pressed {", 1)[1].split("}", 1)[0]
        focus = qss.split("QPushButton:focus {", 1)[1].split("}", 1)[0]
        assert "margin: 1px" in base
        assert "border: 1px solid" in base
        assert "border: 1px solid" in hover
        assert "border: 1px solid" in pressed
        assert "border: 1px solid" in focus


def test_stream_parameters_button_is_persistently_red_in_both_themes():
    for name in ("light", "dark"):
        qss = stylesheet(name)
        base = qss.split("QPushButton#StreamParametersButton {", 1)[1].split("}", 1)[0]
        hover = qss.split("QPushButton#StreamParametersButton:hover {", 1)[1].split("}", 1)[0]
        pressed = qss.split("QPushButton#StreamParametersButton:pressed {", 1)[1].split("}", 1)[0]
        assert "background: #D92D3A" in base
        assert "color: #FFFFFF" in base
        assert "border: 1px solid" in base
        assert "background: #C62836" in hover
        assert "color: #FFFFFF" in hover
        assert "background: #A61F2A" in pressed


def test_updater_php_download_remains_on_overview_and_integrity_checked():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    manifest = __import__("json").loads(
        (root / "server_components" / "dch_site_handler" / "manifest.json").read_text(encoding="utf-8")
    )
    updater = manifest["files"]["cloud-agent/updater.php"]
    updater_path = root / "server_components" / "dch_site_handler" / updater["path"]
    import hashlib
    assert hashlib.sha256(updater_path.read_bytes()).hexdigest() == updater["sha256"]
    assert "def _download_site_updater(self)" in main
    assert "QSaveFile" in main and "QFileDialog.getSaveFileName" in main
    assert "hashlib.sha256(contents).hexdigest()" in main
    assert 'self.updater_download_button = QPushButton("Скачать обновлятор для хостинга")' in main
    assert "downloadUpdaterRequested.connect(self._download_site_updater)" not in main
    assert "downloadUpdaterRequested" not in streams
    assert 'self.download_updater_button = QPushButton("Скачать обновлятор для хостинга")' not in streams
    assert 'self.updater_download_button = QPushButton("Скачать обновлятор для хостинга")' in main


def test_overview_status_cards_keep_semantic_icons_in_compact_layout():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")
    for icon in ("status-active.svg", "status-ready.svg", "status-waiting.svg"):
        assert f'icon_name="{icon}"' in main
        assert f'"{icon}"' in spec
    assert "icon.setFixedSize(32, 32)" in main
    assert "QSize(28, 28)" in main
    assert "layout = QHBoxLayout(frame)" in main
    assert "QLabel#StatusCardIcon" in stylesheet("light")


def test_input_field_focus_outlines_keep_consistent_geometry_in_both_themes():
    for name in ("light", "dark"):
        qss = stylesheet(name)
        base = qss.split("QLineEdit,", 1)[1].split("}", 1)[0]
        focus = qss.split("QLineEdit:focus", 1)[1].split("}", 1)[0]
        assert "margin: 1px" in base
        assert "border: 1px solid" in base
        assert "margin: 1px" in focus
        assert "border: 1px solid" in focus


def test_agent_editor_and_secret_table_use_theme_aware_spacious_layout():
    root = Path(__file__).resolve().parents[1]
    agents = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    theme_source = (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    assert 'self.setObjectName("AgentEditDialog")' in agents
    assert 'body.setObjectName("AgentEditBody")' in agents
    assert 'scroll.setObjectName("AgentEditScroll")' in agents
    assert "self.secrets_table.setRowHeight(row, 54)" in agents
    assert "self.secrets_table.setRowHeight(row, 42)" not in agents
    assert 'cell.setObjectName("AgentSecretRemoveCell")' in agents
    assert "Qt.AlignmentFlag.AlignCenter" in agents
    assert "QDialog#AgentEditDialog" in theme_source
    assert "QWidget#AgentEditBody" in theme_source
    assert 'QPushButton#AgentSecretRemoveButton:hover {{ background: transparent; color: {"#111111" if theme == "light" else "#FFFFFF"};' in theme_source


def test_voice_notification_events_use_two_columns_without_changing_event_keys():
    root = Path(__file__).resolve().parents[1]
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert 'events_layout = QGridLayout(events_group)' in main
    assert 'events_layout.addWidget(control, index if index < 4 else index - 4, 0 if index < 4 else 1)' in main
    for event_key in (
        '"receive"', '"send"', '"receive_error"', '"send_error"',
        '"processing_error"', '"connection_error"', '"connection_restored"',
    ):
        assert event_key in main


def test_stream_list_wraps_text_and_recalculates_row_heights_on_resize():
    root = Path(__file__).resolve().parents[1]
    streams = (root / "app" / "ui" / "streams.py").read_text(encoding="utf-8")
    assert "Qt.ScrollBarPolicy.ScrollBarAlwaysOff" in streams
    assert "Qt.TextElideMode.ElideNone" in streams
    assert "def _stream_item_height(self, text: str)" in streams
    assert "def _update_stream_item_heights(self)" in streams
    assert "def resizeEvent(self, event)" in streams
    assert 'line = "\\n".join(lines)' in streams


def test_overview_numeric_counters_use_non_fading_minimum_width_labels():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "value_label = QLabel(value)" in source
    assert "value_label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)" in source
    assert "value_label = FadeTextLabel(value, strong=True)" not in source


def test_confirmed_orphan_deletion_is_atomic_and_job_scoped():
    root = Path(__file__).resolve().parents[1]
    agent = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    overview = (root / "app" / "ui" / "task_overview.py").read_text(encoding="utf-8")
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "def delete_orphan_task(" in agent
    assert "commit_tree_changes(" in agent
    assert "expected_head_sha=head_sha" in agent
    assert 'actions.append(("delete",' in overview
    assert 'self.agent.delete_orphan_task(self.stream_id, self.job_id)' in main



def test_terminal_task_actions_offer_permanent_delete_and_inspection_is_explained():
    root = Path(__file__).resolve().parents[1]
    overview = (root / "app" / "ui" / "task_overview.py").read_text(encoding="utf-8")
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    agent = (root / "app" / "cloud_agent" / "agent.py").read_text(encoding="utf-8")
    assert 'actions.append(("delete", "Безвозвратно удалить неуспешное задание и все его файлы"))' in overview
    assert 'elif action == "inspect" and isinstance(result, dict):' in main
    assert 'completed_status not in {"failed", "cancelled"}' in agent
    assert "Задание уже успешно завершено." in agent



def test_task_history_retention_and_history_controls_are_part_of_the_overview():
    root = Path(__file__).resolve().parents[1]
    overview = (root / "app" / "ui" / "task_overview.py").read_text(encoding="utf-8")
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "TERMINAL_RETENTION_SECONDS = 60" in overview
    assert "cloud-agent-task-history/v1" in overview
    assert "self.history_toggle = QPushButton" in overview
    assert "self.history_table = QTableWidget" in overview
    assert '"open_report"' in overview and '"retry"' in overview and '"delete"' in overview
    assert "self._history.pop(key, None)" in overview
    assert "QDesktopServices.openUrl(QUrl(url))" in main
    assert "self.active_tasks_table.set_theme(self.theme)" in main


def test_theme_aware_icons_replace_fixed_qt_icons_in_task_and_agent_actions():
    root = Path(__file__).resolve().parents[1]
    overview = (root / "app" / "ui" / "task_overview.py").read_text(encoding="utf-8")
    agents = (root / "app" / "ui" / "agents.py").read_text(encoding="utf-8")
    theme = (root / "app" / "ui" / "theme.py").read_text(encoding="utf-8")
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")
    assert "def themed_icon(" in theme
    assert "QSvgRenderer" in theme
    assert "standardIcon" not in overview
    assert "standardIcon" not in agents
    for name in (
        "trash.svg", "stop.svg", "info.svg", "retry.svg", "external-link.svg",
        "folder.svg", "file.svg", "export.svg", "import.svg",
    ):
        assert (root / "app" / "ui" / "icons" / name).is_file()
        assert f'"{name}"' in spec
    for name in ("light", "dark"):
        qss = stylesheet(name)
        assert "QTableWidget#TaskHistoryTable" in qss
        assert "QPushButton#TaskHistoryToggle" in qss
