<?php
declare(strict_types=1);

/**
 * DCH Site Handler updater.
 *
 * This file is deliberately standalone: it must remain usable when handler.php
 * and handler_security.php are missing. It only replaces three fixed files and
 * never reads or changes the main handler API key or site database.
 */
const DCH_UPDATER_VERSION = '1.0.0';
const DCH_UPDATER_MANAGED_FILES = ['handler_security.php', 'handler.php', 'dch-updater.php'];
const DCH_UPDATER_MAX_BODY = 16 * 1024 * 1024;

function dchu_json(bool $ok, string $message, array $data = [], int $status = 200): void
{
    if (!headers_sent()) {
        http_response_code($status);
        header('Content-Type: application/json; charset=utf-8');
        header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
        header('X-Content-Type-Options: nosniff');
        header('Referrer-Policy: no-referrer');
    }
    echo json_encode(array_merge(['ok' => $ok, 'message' => $message], $data),
        JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

function dchu_html(int $status, string $title, string $message, ?string $key = null): void
{
    if (ob_get_level() > 0) {
        @ob_clean();
    }
    http_response_code($status);
    header('Content-Type: text/html; charset=utf-8');
    header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
    header('Pragma: no-cache');
    header('Expires: 0');
    header('X-Robots-Tag: noindex, nofollow, noarchive');
    header('X-Content-Type-Options: nosniff');
    header('Referrer-Policy: no-referrer');
    header("Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'");
    $safeTitle = htmlspecialchars($title, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    $safeMessage = htmlspecialchars($message, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    echo '<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">';
    echo '<title>' . $safeTitle . '</title><style>body{font:16px system-ui,sans-serif;max-width:760px;margin:48px auto;padding:0 20px;color:#20242a}h1{font-size:24px}textarea{box-sizing:border-box;width:100%;min-height:112px;font:13px ui-monospace,monospace;overflow-wrap:anywhere;padding:12px}p{line-height:1.55}.warn{padding:12px;background:#fff4d6;border-left:4px solid #c58b16}</style></head><body>';
    echo '<h1>' . $safeTitle . '</h1><p>' . $safeMessage . '</p>';
    if ($key !== null) {
        echo '<label for="dch-updater-key"><strong>Новый ключ обновлятора DCH Site Handler</strong></label>';
        echo '<textarea id="dch-updater-key" readonly spellcheck="false">' .
            htmlspecialchars($key, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8') . '</textarea>';
        echo '<p class="warn"><strong>Сохраните ключ сейчас.</strong> Он показывается только в этом первом HTTPS-ответе. Позже существующий ключ не раскрывается повторно и не заменяется.</p>';
    }
    echo '</body></html>';
}

function dchu_is_first_browser_visit(): bool
{
    return ($_SERVER['REQUEST_METHOD'] ?? '') === 'GET'
        && stripos((string) ($_SERVER['HTTP_ACCEPT'] ?? ''), 'text/html') !== false;
}

function dchu_is_https(): bool
{
    $secure = (!empty($_SERVER['HTTPS']) && strtolower((string) $_SERVER['HTTPS']) !== 'off')
        || (string) ($_SERVER['SERVER_PORT'] ?? '') === '443';
    if (!$secure && getenv('DCH_TRUST_PROXY_HTTPS') === '1') {
        $proto = strtolower(trim(explode(',', (string) ($_SERVER['HTTP_X_FORWARDED_PROTO'] ?? ''))[0]));
        $secure = $proto === 'https';
    }
    return $secure;
}

function dchu_domain_from_host(): string
{
    $host = trim((string) ($_SERVER['HTTP_HOST'] ?? $_SERVER['SERVER_NAME'] ?? ''));
    if ($host === '' || strlen($host) > 300 || preg_match('~[\x00-\x20/\\\\@?#]~', $host)) {
        throw new RuntimeException('Не удалось определить домен первого запуска.');
    }
    $parsed = parse_url('https://' . $host);
    $domain = strtolower(rtrim((string) ($parsed['host'] ?? ''), '.'));
    if ($domain === '' || !preg_match('/^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*$/D', $domain)) {
        throw new RuntimeException('HTTP Host не является корректным DNS-доменом.');
    }
    return $domain;
}

function dchu_validate_key(string $key): string
{
    $parts = explode('.', trim($key));
    if (count($parts) !== 3 || !preg_match('/^[a-f0-9]{64}$/D', $parts[0])
        || !preg_match('/^[a-f0-9]{64}$/D', $parts[2])) {
        throw new RuntimeException('Ключ обновлятора имеет неверный формат.');
    }
    $domain = base64_decode($parts[1], true);
    if (!is_string($domain) || $domain === '' || strlen($domain) > 253
        || strtolower($domain) !== $domain
        || !preg_match('/^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*$/D', $domain)) {
        throw new RuntimeException('Домен внутри ключа обновлятора имеет неверный формат.');
    }
    return $domain;
}

function dchu_private_directory(string $baseDir): string
{
    $base = realpath($baseDir);
    if ($base === false || !is_dir($base)) {
        throw new RuntimeException('Не удалось определить корневой каталог сайта.');
    }
    $suffix = substr(hash('sha256', $base), 0, 16);
    $configured = trim((string) getenv('DCH_HANDLER_PRIVATE_DIR'));
    $external = $configured !== '' ? $configured
        : dirname($base) . DIRECTORY_SEPARATOR . '.deepseekchat-handler-' . $suffix;
    $external = rtrim($external, DIRECTORY_SEPARATOR);
    $inside = static function (string $candidate, string $root): bool {
        $candidate = rtrim($candidate, DIRECTORY_SEPARATOR);
        $root = rtrim($root, DIRECTORY_SEPARATOR);
        return $candidate === $root || str_starts_with($candidate, $root . DIRECTORY_SEPARATOR);
    };
    $isAbsolute = $external !== '' && ($external[0] === DIRECTORY_SEPARATOR
        || preg_match('/^[A-Za-z]:[\\\\\/]/', $external));
    if ($isAbsolute && !$inside($external, $base)) {
        if (!is_dir($external) && !@mkdir($external, 0700, true) && !is_dir($external)) {
            $external = '';
        }
        if ($external !== '' && !is_link($external)) {
            $real = realpath($external);
            if ($real !== false && !$inside($real, $base) && is_writable($real) && is_readable($real)) {
                @chmod($real, 0700);
                $probe = $real . DIRECTORY_SEPARATOR . '.dchu-write-' . bin2hex(random_bytes(6));
                if (@file_put_contents($probe, "ok\n", LOCK_EX) !== false) {
                    @chmod($probe, 0600);
                    @unlink($probe);
                    return $real;
                }
            }
        }
    }

    // Match the established DCH fallback directory and keep it outside ordinary
    // Site Files API access. The existing handler uses the same directory name.
    $internal = $base . DIRECTORY_SEPARATOR . '.deepseekchat-private-' . $suffix;
    if (is_link($internal)) {
        throw new RuntimeException('Внутреннее закрытое хранилище является символической ссылкой.');
    }
    if (!is_dir($internal) && !@mkdir($internal, 0700, true) && !is_dir($internal)) {
        throw new RuntimeException('Не удалось создать закрытое хранилище обновлятора.');
    }
    @chmod($internal, 0700);
    $deny = $internal . DIRECTORY_SEPARATOR . '.htaccess';
    $denyText = "Require all denied\nDeny from all\n";
    if (!is_file($deny) || !str_contains((string) @file_get_contents($deny), 'Require all denied')) {
        $tmp = @tempnam($internal, '.deny-');
        if ($tmp === false || @file_put_contents($tmp, $denyText, LOCK_EX) === false
            || !@chmod($tmp, 0600) || !@rename($tmp, $deny)) {
            if (is_string($tmp) && is_file($tmp)) { @unlink($tmp); }
            throw new RuntimeException('Не удалось закрыть внутреннее хранилище от HTTP-доступа.');
        }
    }
    $index = $internal . DIRECTORY_SEPARATOR . 'index.php';
    if (!is_file($index) && @file_put_contents($index, "<?php http_response_code(404); exit;\n", LOCK_EX) === false) {
        throw new RuntimeException('Не удалось подготовить index.php внутреннего хранилища.');
    }
    @chmod($index, 0600);
    $probe = $internal . DIRECTORY_SEPARATOR . '.dchu-write-' . bin2hex(random_bytes(6));
    if (@file_put_contents($probe, "ok\n", LOCK_EX) === false) {
        throw new RuntimeException('Внутреннее хранилище недоступно для записи.');
    }
    @chmod($probe, 0600);
    @unlink($probe);
    return $internal;
}

function dchu_create_first_key(string $privateDir, string $domain): array
{
    $keyPath = $privateDir . DIRECTORY_SEPARATOR . 'dch_updater_api.key';
    $lockPath = $privateDir . DIRECTORY_SEPARATOR . '.dch-updater-key-bootstrap.lock';
    $usedMarker = $privateDir . DIRECTORY_SEPARATOR . '.dch-updater-key-bootstrap.used';
    if (is_link($lockPath) || is_link($keyPath) || is_link($usedMarker)) {
        throw new RuntimeException('Файл первичной настройки ключа является символической ссылкой.');
    }
    $lock = @fopen($lockPath, 'c');
    if (!is_resource($lock)) {
        throw new RuntimeException('Не удалось открыть блокировку первичной настройки ключа.');
    }
    @chmod($lockPath, 0600);
    if (!@flock($lock, LOCK_EX)) {
        @fclose($lock);
        throw new RuntimeException('Не удалось заблокировать первичную настройку ключа.');
    }
    try {
        clearstatcache(true, $keyPath);
        if (is_file($keyPath)) {
            $existing = trim((string) @file_get_contents($keyPath));
            return ['key' => $existing, 'domain' => dchu_validate_key($existing), 'created' => false];
        }
        if (file_exists($usedMarker)) {
            throw new RuntimeException('Первичная настройка уже выполнялась. Ключ не пересоздаётся автоматически.');
        }
        $key = bin2hex(random_bytes(32)) . '.' . base64_encode($domain) . '.' . bin2hex(random_bytes(32));
        $tmp = @tempnam($privateDir, '.dchu-key-');
        if ($tmp === false) {
            throw new RuntimeException('Не удалось создать временный файл ключа.');
        }
        try {
            if (@file_put_contents($tmp, $key . "\n", LOCK_EX) === false || !@chmod($tmp, 0600)
                || !@rename($tmp, $keyPath) || !@chmod($keyPath, 0600)
                || !hash_equals($key, trim((string) @file_get_contents($keyPath)))) {
                @unlink($keyPath);
                throw new RuntimeException('Не удалось сохранить и проверить ключ обновлятора.');
            }
        } finally {
            if (is_file($tmp)) { @unlink($tmp); }
        }
        $markerTmp = @tempnam($privateDir, '.dchu-used-');
        if ($markerTmp === false) {
            @unlink($keyPath);
            throw new RuntimeException('Не удалось создать отметку однократной настройки.');
        }
        try {
            if (@file_put_contents($markerTmp, gmdate('c') . "\n", LOCK_EX) === false
                || !@chmod($markerTmp, 0600) || !@rename($markerTmp, $usedMarker)
                || !@chmod($usedMarker, 0600)) {
                @unlink($keyPath);
                throw new RuntimeException('Не удалось сохранить отметку однократной настройки.');
            }
        } finally {
            if (is_file($markerTmp)) { @unlink($markerTmp); }
        }
        return ['key' => $key, 'domain' => $domain, 'created' => true];
    } finally {
        @flock($lock, LOCK_UN);
        @fclose($lock);
    }
}

function dchu_file_version(string $name, string $source): ?string
{
    $constant = $name === 'handler.php' ? 'DCH_HANDLER_VERSION'
        : ($name === 'dch-updater.php' ? 'DCH_UPDATER_VERSION' : '');
    if ($constant === '') { return null; }
    $pattern = '/(?:const\s+' . preg_quote($constant, '/') . '\s*=\s*|define\s*\(\s*[\'"]' .
        preg_quote($constant, '/') . '[\'"]\s*,\s*)[\'"]([0-9]+\.[0-9]+\.[0-9]+)[\'"]/';
    return preg_match($pattern, $source, $m) ? $m[1] : null;
}

function dchu_php_syntax_ok(string $source): bool
{
    try {
        token_get_all($source, TOKEN_PARSE);
        return true;
    } catch (ParseError $e) {
        return false;
    }
}

function dchu_status(string $root): array
{
    $files = [];
    foreach (DCH_UPDATER_MANAGED_FILES as $name) {
        $path = $root . DIRECTORY_SEPARATOR . $name;
        clearstatcache(true, $path);
        $exists = is_file($path) && !is_link($path);
        $readable = $exists && is_readable($path);
        $source = $readable ? (string) @file_get_contents($path) : '';
        $files[$name] = [
            'exists' => $exists,
            'readable' => $readable,
            'size_bytes' => $readable ? strlen($source) : null,
            'sha256' => $readable ? hash('sha256', $source) : null,
            'syntax_ok' => $readable ? dchu_php_syntax_ok($source) : false,
            'version' => $readable ? dchu_file_version($name, $source) : null,
        ];
    }
    return ['updater_version' => DCH_UPDATER_VERSION, 'files' => $files];
}

function dchu_safe_backup_id(string $value): string
{
    if (!preg_match('/^[a-f0-9]{24}$/D', $value)) {
        throw new RuntimeException('Некорректный идентификатор резервной копии.');
    }
    return $value;
}

function dchu_restore_backup(string $root, string $privateDir, string $backupId): array
{
    $backupId = dchu_safe_backup_id($backupId);
    $backupDir = $privateDir . DIRECTORY_SEPARATOR . 'dch-updater-backups' . DIRECTORY_SEPARATOR . $backupId;
    $metaPath = $backupDir . DIRECTORY_SEPARATOR . 'manifest.json';
    if (is_link($backupDir) || !is_file($metaPath) || is_link($metaPath)) {
        throw new RuntimeException('Резервная копия не найдена.');
    }
    $meta = json_decode((string) @file_get_contents($metaPath), true);
    if (!is_array($meta) || !is_array($meta['files'] ?? null)) {
        throw new RuntimeException('Манифест резервной копии повреждён.');
    }
    $restored = [];
    foreach (DCH_UPDATER_MANAGED_FILES as $name) {
        $target = $root . DIRECTORY_SEPARATOR . $name;
        if (is_link($target) || (file_exists($target) && !is_file($target))) {
            throw new RuntimeException('Целевой файл имеет недопустимый тип: ' . $name);
        }
        $entry = $meta['files'][$name] ?? null;
        if (!is_array($entry)) {
            throw new RuntimeException('В резервной копии отсутствует запись: ' . $name);
        }
        if (empty($entry['exists'])) {
            if (is_file($target) && !@unlink($target)) {
                throw new RuntimeException('Не удалось удалить новый файл при откате: ' . $name);
            }
            $restored[] = $name . ':removed';
            continue;
        }
        $source = $backupDir . DIRECTORY_SEPARATOR . $name;
        if (!is_file($source) || is_link($source)) {
            throw new RuntimeException('Файл резервной копии отсутствует: ' . $name);
        }
        $tmp = @tempnam($root, '.dchu-rollback-');
        if ($tmp === false || !@copy($source, $tmp)) {
            if (is_string($tmp) && is_file($tmp)) { @unlink($tmp); }
            throw new RuntimeException('Не удалось подготовить восстановление: ' . $name);
        }
        @chmod($tmp, (int) ($entry['mode'] ?? 0644) & 0777);
        if (!@rename($tmp, $target)) {
            @unlink($tmp);
            throw new RuntimeException('Не удалось восстановить файл: ' . $name);
        }
        $restored[] = $name;
    }
    if (function_exists('opcache_invalidate')) {
        foreach (DCH_UPDATER_MANAGED_FILES as $name) { @opcache_invalidate($root . DIRECTORY_SEPARATOR . $name, true); }
    }
    return ['restored' => $restored, 'backup_id' => $backupId];
}

function dchu_create_backup(string $root, string $privateDir): string
{
    $backupRoot = $privateDir . DIRECTORY_SEPARATOR . 'dch-updater-backups';
    if (!is_dir($backupRoot) && !@mkdir($backupRoot, 0700, true) && !is_dir($backupRoot)) {
        throw new RuntimeException('Не удалось создать каталог резервных копий.');
    }
    @chmod($backupRoot, 0700);
    $id = bin2hex(random_bytes(12));
    $directory = $backupRoot . DIRECTORY_SEPARATOR . $id;
    if (!@mkdir($directory, 0700)) {
        throw new RuntimeException('Не удалось создать резервную копию.');
    }
    $meta = ['created_at' => gmdate('c'), 'files' => []];
    try {
        foreach (DCH_UPDATER_MANAGED_FILES as $name) {
            $path = $root . DIRECTORY_SEPARATOR . $name;
            if (is_link($path) || (file_exists($path) && !is_file($path))) {
                throw new RuntimeException('Целевой файл имеет недопустимый тип: ' . $name);
            }
            if (is_file($path)) {
                $destination = $directory . DIRECTORY_SEPARATOR . $name;
                if (!@copy($path, $destination)) {
                    throw new RuntimeException('Не удалось скопировать резервную копию: ' . $name);
                }
                @chmod($destination, 0600);
                $meta['files'][$name] = [
                    'exists' => true,
                    'mode' => (int) (fileperms($path) ?: 0644) & 0777,
                    'sha256' => hash_file('sha256', $destination),
                ];
            } else {
                $meta['files'][$name] = ['exists' => false, 'mode' => 0644, 'sha256' => null];
            }
        }
        $metaPath = $directory . DIRECTORY_SEPARATOR . 'manifest.json';
        if (@file_put_contents($metaPath, json_encode($meta, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES), LOCK_EX) === false) {
            throw new RuntimeException('Не удалось записать манифест резервной копии.');
        }
        @chmod($metaPath, 0600);
    } catch (Throwable $e) {
        foreach (glob($directory . DIRECTORY_SEPARATOR . '*') ?: [] as $file) { if (is_file($file)) { @unlink($file); } }
        @rmdir($directory);
        throw $e;
    }
    // Keep the most recent five rollback points.
    $directories = glob($backupRoot . DIRECTORY_SEPARATOR . '[a-f0-9]*', GLOB_ONLYDIR) ?: [];
    usort($directories, static fn(string $a, string $b): int => (int) @filemtime($b) <=> (int) @filemtime($a));
    foreach (array_slice($directories, 5) as $old) {
        foreach (glob($old . DIRECTORY_SEPARATOR . '*') ?: [] as $file) { if (is_file($file)) { @unlink($file); } }
        @rmdir($old);
    }
    return $id;
}

function dchu_stage_package(array $payload, string $root, string $privateDir): array
{
    $files = $payload['files'] ?? null;
    if (!is_array($files) || count($files) !== 3) {
        throw new RuntimeException('Пакет должен содержать ровно три PHP-файла.');
    }
    $contents = [];
    foreach (DCH_UPDATER_MANAGED_FILES as $name) {
        $entry = $files[$name] ?? null;
        if (!is_array($entry) || !is_string($entry['content_base64'] ?? null)
            || !is_string($entry['sha256'] ?? null) || !preg_match('/^[a-f0-9]{64}$/D', $entry['sha256'])) {
            throw new RuntimeException('Некорректное описание файла пакета: ' . $name);
        }
        $raw = base64_decode($entry['content_base64'], true);
        if (!is_string($raw) || strlen($raw) > 8 * 1024 * 1024
            || !hash_equals($entry['sha256'], hash('sha256', $raw))
            || !dchu_php_syntax_ok($raw)) {
            throw new RuntimeException('Контрольная сумма или PHP-синтаксис не прошли проверку: ' . $name);
        }
        $contents[$name] = $raw;
    }
    $handlerVersion = dchu_file_version('handler.php', $contents['handler.php']);
    $updaterVersion = dchu_file_version('dch-updater.php', $contents['dch-updater.php']);
    if ($handlerVersion === null || $updaterVersion === null
        || $handlerVersion !== (string) ($payload['handler_version'] ?? '')
        || $updaterVersion !== (string) ($payload['updater_version'] ?? '')) {
        throw new RuntimeException('Версии PHP-файлов не совпадают с манифестом пакета.');
    }
    if (!str_contains($contents['handler.php'], "require_once __DIR__ . '/handler_security.php'")) {
        throw new RuntimeException('Основной обработчик не подключает парный файл handler_security.php.');
    }

    $staged = [];
    try {
        foreach ($contents as $name => $source) {
            $tmp = @tempnam($root, '.dchu-stage-');
            if ($tmp === false || @file_put_contents($tmp, $source, LOCK_EX) !== strlen($source)
                || !@chmod($tmp, 0644) || !dchu_php_syntax_ok((string) @file_get_contents($tmp))) {
                if (is_string($tmp) && is_file($tmp)) { @unlink($tmp); }
                throw new RuntimeException('Не удалось подготовить файл обновления: ' . $name);
            }
            $staged[$name] = $tmp;
        }
        $backupId = dchu_create_backup($root, $privateDir);
        // Replace dependency first, entry point second, updater last. On failure
        // the complete original file set is restored from the backup point.
        foreach (['handler_security.php', 'handler.php', 'dch-updater.php'] as $name) {
            $target = $root . DIRECTORY_SEPARATOR . $name;
            if (is_link($target) || (file_exists($target) && !is_file($target))) {
                throw new RuntimeException('Целевой путь имеет недопустимый тип: ' . $name);
            }
            if (!@rename($staged[$name], $target)) {
                throw new RuntimeException('Не удалось атомарно установить файл: ' . $name);
            }
            unset($staged[$name]);
            @chmod($target, 0644);
        }
        if (function_exists('opcache_invalidate')) {
            foreach (DCH_UPDATER_MANAGED_FILES as $name) { @opcache_invalidate($root . DIRECTORY_SEPARATOR . $name, true); }
        }
        return ['backup_id' => $backupId, 'handler_version' => $handlerVersion,
            'updater_version' => $updaterVersion, 'files' => dchu_status($root)['files']];
    } catch (Throwable $e) {
        foreach ($staged as $tmp) { if (is_file($tmp)) { @unlink($tmp); } }
        if (isset($backupId)) {
            try { dchu_restore_backup($root, $privateDir, $backupId); } catch (Throwable $ignored) {}
        }
        throw $e;
    }
}

if (defined('DCH_UPDATER_TEST_MODE')) {
    return;
}

$__dchuRoot = realpath(__DIR__);
if ($__dchuRoot === false || !is_dir($__dchuRoot)) {
    dchu_json(false, 'Не удалось определить каталог сайта.', [], 503);
}
try {
    $__dchuPrivate = dchu_private_directory($__dchuRoot);
    $__dchuKeyPath = $__dchuPrivate . DIRECTORY_SEPARATOR . 'dch_updater_api.key';
    $__dchuFirstVisit = dchu_is_first_browser_visit();

    if (($_SERVER['REQUEST_METHOD'] ?? '') === 'GET' && $__dchuFirstVisit) {
        if (!dchu_is_https()) {
            dchu_html(403, 'Для первичной настройки требуется HTTPS',
                'Откройте https://<ваш-домен>/dch-updater.php. Через обычный HTTP ключ не создаётся.');
            exit;
        }
        $__dchuSetup = dchu_create_first_key($__dchuPrivate, dchu_domain_from_host());
        if (!empty($__dchuSetup['created'])) {
            dchu_html(200, 'DCH Updater: ключ создан',
                'Первый HTTPS-переход завершил настройку. Скопируйте ключ и сохраните его в Cloud Agent.', $__dchuSetup['key']);
            exit;
        }
        dchu_html(409, 'DCH Updater уже настроен',
            'Ключ уже существует. Он намеренно не показывается повторно и не заменяется.');
        exit;
    }

    if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
        dchu_json(false, 'Используйте POST для API обновлятора.', [], 405);
    }
    if (!dchu_is_https()) {
        dchu_json(false, 'Для API обновлятора требуется HTTPS.', [], 403);
    }
    $length = max(0, (int) ($_SERVER['CONTENT_LENGTH'] ?? 0));
    if ($length > DCH_UPDATER_MAX_BODY) {
        dchu_json(false, 'Размер запроса превышает допустимый предел.', [], 413);
    }
    $headers = function_exists('getallheaders') ? (getallheaders() ?: []) : [];
    $providedKey = (string) ($_SERVER['HTTP_X_DCH_UPDATER_KEY'] ?? '');
    foreach ($headers as $headerName => $headerValue) {
        if (strtolower((string) $headerName) === 'x-dch-updater-key') {
            $providedKey = is_string($headerValue) ? $headerValue : '';
            break;
        }
    }
    if ($providedKey === '' || !is_file($__dchuKeyPath) || is_link($__dchuKeyPath)) {
        dchu_json(false, 'Ключ обновлятора не настроен или не передан.', [], 403);
    }
    $__dchuStoredKey = trim((string) @file_get_contents($__dchuKeyPath));
    $__dchuDomain = dchu_validate_key($__dchuStoredKey);
    if (!hash_equals($__dchuStoredKey, $providedKey)) {
        dchu_json(false, 'Неверный ключ обновлятора.', [], 403);
    }
    $hostHeader = trim((string) ($_SERVER['HTTP_HOST'] ?? $_SERVER['SERVER_NAME'] ?? ''));
    $hostParts = parse_url('https://' . $hostHeader);
    $requestDomain = strtolower(rtrim((string) ($hostParts['host'] ?? ''), '.'));
    if ($requestDomain === '' || !hash_equals($__dchuDomain, $requestDomain)) {
        dchu_json(false, 'Домен запроса не совпадает с доменом ключа обновлятора.', [], 421);
    }
    $contentType = strtolower(trim(explode(';', (string) ($_SERVER['CONTENT_TYPE'] ?? ''))[0]));
    if ($contentType !== 'application/json') {
        dchu_json(false, 'Разрешён только application/json.', [], 415);
    }
    $rawBody = file_get_contents('php://input', false, null, 0, DCH_UPDATER_MAX_BODY + 1);
    if (!is_string($rawBody) || strlen($rawBody) > DCH_UPDATER_MAX_BODY) {
        dchu_json(false, 'Не удалось прочитать JSON-запрос.', [], 413);
    }
    $payload = json_decode($rawBody, true, 32);
    if (!is_array($payload)) {
        dchu_json(false, 'Некорректный JSON-запрос.', [], 400);
    }
    $operation = (string) ($payload['op'] ?? '');
    if ($operation === 'status') {
        dchu_json(true, 'Состояние серверных компонентов получено.', dchu_status($__dchuRoot));
    }
    if ($operation === 'install') {
        $result = dchu_stage_package($payload, $__dchuRoot, $__dchuPrivate);
        dchu_json(true, 'Серверные компоненты установлены.', $result);
    }
    if ($operation === 'rollback') {
        $result = dchu_restore_backup($__dchuRoot, $__dchuPrivate, (string) ($payload['backup_id'] ?? ''));
        dchu_json(true, 'Предыдущая версия серверных компонентов восстановлена.', $result);
    }
    dchu_json(false, 'Неизвестная операция обновлятора.', [], 400);
} catch (Throwable $e) {
    error_log('[DCH_UPDATER] ' . preg_replace('/[\x00-\x1F\x7F]+/', ' ', $e->getMessage()));
    dchu_json(false, 'Операция обновлятора не выполнена: ' . $e->getMessage(), [], 400);
}
