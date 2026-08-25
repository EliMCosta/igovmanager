<?php

declare(strict_types=1);

require_once '/var/www/glpi/inc/includes.php';

function required_environment(string $name, string $default): string
{
    $value = trim((string) (getenv($name) ?: $default));
    if ($value === '') {
        throw new RuntimeException(sprintf('%s não pode ser vazio.', $name));
    }
    return $value;
}

$appToken = required_environment('GLPI10_E2E_APP_TOKEN', 'govtic-e2e-app-token');
$userToken = required_environment('GLPI10_E2E_USER_TOKEN', 'govtic-e2e-user-token');
$clientName = '[ACE] GovTIC acceptance client';
$now = date('Y-m-d H:i:s');

Config::setConfigurationValues('core', [
    'enable_api' => 1,
    'enable_api_login_external_token' => 1,
]);

$apiClient = new APIClient();
if ($apiClient->getFromDBByCrit(['name' => $clientName])) {
    $saved = $apiClient->update([
        'id' => $apiClient->getID(),
        'is_active' => 1,
        'app_token' => $appToken,
        'app_token_date' => $now,
        'comment' => 'Credencial determinística exclusiva do ambiente local de aceite.',
    ]);
} else {
    $saved = $apiClient->add([
        'name' => $clientName,
        'is_active' => 1,
        'app_token' => $appToken,
        'app_token_date' => $now,
        'comment' => 'Credencial determinística exclusiva do ambiente local de aceite.',
    ]);
}
if (!$saved) {
    throw new RuntimeException('O modelo APIClient do GLPI recusou a credencial de aceite.');
}

$user = new User();
if (!$user->getFromDBByCrit(['name' => 'glpi'])) {
    throw new RuntimeException('O usuário administrativo glpi não foi encontrado.');
}
if (!$user->update([
    'id' => $user->getID(),
    'api_token' => $userToken,
    'api_token_date' => $now,
])) {
    throw new RuntimeException('O modelo User do GLPI recusou o token de API de aceite.');
}

$key = new GLPIKey();
$apiClient->getFromDBByCrit(['name' => $clientName]);
$user->getFromDBByCrit(['name' => 'glpi']);
if ($key->decrypt((string) $apiClient->fields['app_token']) !== $appToken) {
    throw new RuntimeException('A verificação do App-Token persistido no GLPI falhou.');
}
if ($key->decrypt((string) $user->fields['api_token']) !== $userToken) {
    throw new RuntimeException('A verificação do User-Token persistido no GLPI falhou.');
}

fwrite(STDOUT, "API do GLPI habilitada e tokens de aceite provisionados.\n");
