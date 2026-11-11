#!/bin/sh
# Start the tester stack (compose.testbed.yml). First run generates secrets and an
# sslip.io host name for the VM's public IP in deploy/testbed/testbed.env.
# For backup and dataset replacement, follow docs/development/testbed.md.
set -eu
cd "$(dirname "$0")/../.."
env_file=deploy/testbed/testbed.env

random() { head -c "$1" /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n'; }
password() { printf '%s!' "$(random 12)"; }

if [ ! -f "$env_file" ]; then
  # ponytail: IPv4 only; set TESTBED_HOST by hand for IPv6 or a real domain.
  ip=$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | cut -d' ' -f1)
  passwords="$(password),$(password),$(password),$(password),$(password)"
  umask 077
  cat > "$env_file" <<EOF
TESTBED_HOST=$(echo "$ip" | tr . -).sslip.io
TESTBED_HTTP_PORT=80
TESTBED_HTTPS_PORT=443
TESTBED_TESTERS=5
DJANGO_SECRET_KEY=$(random 48)
CREDENTIAL_ENCRYPTION_KEYS=$(head -c 32 /dev/urandom | base64 | tr '+/' '-_')
POSTGRES_PASSWORD=$(random 24)
TESTBED_PASSWORD=$(password)
TESTBED_PASSWORDS=$passwords
EOF
  echo "Created $env_file."
fi
. "./$env_file"

# Top up when upgrading an existing testbed: keep existing persona passwords and
# append only for new personas. Order matches testbed_data.PERSONAS.
personas="bruno.governanca carla.conformidade diego.arquiteto elena.contratos fabio.fiscal gina.editorial hugo.auditor iris.leitora marta.projetos joao.multifuncao katia.tic lucas.orcamento rafael.execucao olivia.financeiro paulo.pagamentos"
persona_passwords=${TESTBED_PERSONA_PASSWORDS:-}
have=$(printf '%s' "$persona_passwords" | tr , '\n' | grep -c . || true)
set -- $personas
if [ "$have" -lt "$#" ]; then
  while [ "$have" -lt "$#" ]; do
    persona_passwords="${persona_passwords:+$persona_passwords,}$(password)"
    have=$((have + 1))
  done
  umask 077
  sed -i '/^TESTBED_PERSONA_PASSWORDS=/d' "$env_file"
  [ -s "$env_file" ] && [ -n "$(tail -c 1 "$env_file")" ] && printf '\n' >> "$env_file"
  printf 'TESTBED_PERSONA_PASSWORDS=%s\n' "$persona_passwords" >> "$env_file"
  TESTBED_PERSONA_PASSWORDS=$persona_passwords
fi

# Rootless Podman cannot publish ports below this limit; Let's Encrypt needs 80 and 443.
limit=$(cat /proc/sys/net/ipv4/ip_unprivileged_port_start 2>/dev/null || echo 0)
if [ "$(id -u)" != 0 ] && [ "$TESTBED_HTTP_PORT" -lt "$limit" ]; then
  echo "Rootless Podman cannot bind port $TESTBED_HTTP_PORT. Allow it once with:" >&2
  echo "  echo net.ipv4.ip_unprivileged_port_start=80 | sudo tee /etc/sysctl.d/90-govtic-testbed.conf && sudo sysctl --system" >&2
  exit 1
fi

# Builds the image only when missing; after updating the code run `podman-compose ... build`.
podman-compose --env-file "$env_file" -f compose.testbed.yml up -d

port=":$TESTBED_HTTPS_PORT"; [ "$TESTBED_HTTPS_PORT" = 443 ] && port=""
echo "iGovManager testbed: https://${TESTBED_HOST}${port}/"
echo "admin.local: ${TESTBED_PASSWORD}"
i=1
for p in $(echo "$TESTBED_PASSWORDS" | tr , ' '); do
  [ "$i" -le "$TESTBED_TESTERS" ] && echo "tester$i: $p"
  i=$((i + 1))
done
echo "Demo personas (fictional):"
set -- $personas
for p in $(echo "$TESTBED_PERSONA_PASSWORDS" | tr , ' '); do
  [ "$#" -gt 0 ] || break
  echo "$1: $p"
  shift
done
echo "Seed log: podman logs -f govtic-testbed_init_1"
