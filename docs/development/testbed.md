# Tester stack

A lightweight Podman stack for 1–5 manual testers on a single VM, reachable over HTTPS on a public IP without a domain. It runs only PostgreSQL, the application (web and worker), nginx and Caddy; there is no LDAP, GLPI, object storage or mail server. Use the [acceptance environment](acceptance.md) for automated browser tests and integrations. Do not load production data.

Requirements: `podman`, `podman-compose`, the repository checkout and about 2 GB of RAM.

## Prepare the VM

Once, as an administrator:

```sh
# Rootless Podman may then publish ports 80 and 443 (Let's Encrypt needs both).
echo net.ipv4.ip_unprivileged_port_start=80 | sudo tee /etc/sysctl.d/90-govtic-testbed.conf
sudo sysctl --system
# Open HTTP and HTTPS (also in the cloud provider's security group, if any).
sudo firewall-cmd --permanent --add-service=http --add-service=https && sudo firewall-cmd --reload
# Keep the containers running after logout and restart them after a reboot.
sudo loginctl enable-linger "$USER"
systemctl --user enable --now podman-restart.service
```

## Start

```sh
./deploy/testbed/up.sh
```

The first run writes `deploy/testbed/testbed.env` (gitignored) with random secrets, one password per tester and `TESTBED_HOST`, an [sslip.io](https://sslip.io) name that resolves to the VM's public IP (for example `203-0-113-10.sslip.io`). The script prints the URL and passwords. Caddy obtains a Let's Encrypt certificate for that name on first access; if the IP detection is wrong, edit `TESTBED_HOST` and run `up.sh` again.

Traffic flow: Caddy (host network, ports 80/443, HTTP redirected to HTTPS) → nginx (`127.0.0.1:8080`, `TESTBED_PROXY_PORT`) → web. Caddy runs on the host network so nginx and the login throttle see each tester's real IP. Session and CSRF cookies are `Secure` and HSTS is sent.

## Seeded data

`load_testbed_data` runs on every start and is idempotent:

- `admin.local` (configuration only, `TESTBED_PASSWORD`) and `tester1`…`tester5` (`TESTBED_TESTERS`, passwords in `TESTBED_PASSWORDS`). Testers are global project managers, contract managers and readers.
- The contract spreadsheet mounted from `TESTBED_CONTRACTS_CSV` (default `refs/PAINEL_CONTRATOS_GERENCIAL_ESTRATEGICO_v3.csv`, which is not versioned; copy it to the VM). It is converted to the import template and loaded through the application's contract importer. Contracts stay private until published through the editorial workflow.
- The Scrum project `GOVTIC-DEV` about developing GovTIC, with three sprints, a backlog and tasks assigned to the testers.
- Modules outside projects and contracts are disabled on the first seed. An administrator can re-enable them under module settings; Planning then gates project execution again.

## Operate

```sh
podman-compose --env-file deploy/testbed/testbed.env -f compose.testbed.yml logs -f web
podman-compose --env-file deploy/testbed/testbed.env -f compose.testbed.yml build    # after updating the code, then up.sh
podman-compose --env-file deploy/testbed/testbed.env -f compose.testbed.yml down      # stop, keep data
podman-compose --env-file deploy/testbed/testbed.env -f compose.testbed.yml down -v   # reset all data and certificates
```

Outgoing e-mail is written to the web and worker logs. `down -v` also deletes Caddy's certificates; avoid repeating it often, as Let's Encrypt limits reissues for the same name.

For a local trial without a public IP, set `TESTBED_HOST=localhost` and free ports (e.g. `TESTBED_HTTP_PORT=18080`, `TESTBED_HTTPS_PORT=8443`); Caddy then uses its internal CA.
