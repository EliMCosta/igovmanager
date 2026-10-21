<?php

declare(strict_types=1);

require_once '/var/www/glpi/inc/includes.php';

function required_environment(string $name, string $default): string
{
    $value = trim((string) (getenv($name) ?: $default));
    if ($value === '') {
        throw new RuntimeException(sprintf('%s must not be empty.', $name));
    }
    return $value;
}

$appToken = required_environment('GLPI10_E2E_APP_TOKEN', 'govtic-e2e-app-token');
$userToken = required_environment('GLPI10_E2E_USER_TOKEN', 'govtic-e2e-user-token');
$clientName = '[ACE] iGovManager acceptance client';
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
        'comment' => 'Deterministic credential restricted to the local acceptance environment.',
    ]);
} else {
    $saved = $apiClient->add([
        'name' => $clientName,
        'is_active' => 1,
        'app_token' => $appToken,
        'app_token_date' => $now,
        'comment' => 'Deterministic credential restricted to the local acceptance environment.',
    ]);
}
if (!$saved) {
    throw new RuntimeException('The GLPI APIClient model rejected the acceptance credential.');
}

$user = new User();
if (!$user->getFromDBByCrit(['name' => 'glpi'])) {
    throw new RuntimeException('The glpi administrative user was not found.');
}
if (!$user->update([
    'id' => $user->getID(),
    'api_token' => $userToken,
    'api_token_date' => $now,
])) {
    throw new RuntimeException('The GLPI User model rejected the acceptance API token.');
}

$key = new GLPIKey();
$apiClient->getFromDBByCrit(['name' => $clientName]);
$user->getFromDBByCrit(['name' => 'glpi']);
if ($key->decrypt((string) $apiClient->fields['app_token']) !== $appToken) {
    throw new RuntimeException('Verification of the stored GLPI App-Token failed.');
}
if ($key->decrypt((string) $user->fields['api_token']) !== $userToken) {
    throw new RuntimeException('Verification of the stored GLPI User-Token failed.');
}

fwrite(STDOUT, "GLPI API enabled and acceptance tokens provisioned.\n");
