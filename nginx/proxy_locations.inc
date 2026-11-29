client_max_body_size 26m;
server_tokens off;

gzip on;
gzip_proxied any;
gzip_vary on;
gzip_types text/plain text/css application/json application/javascript image/svg+xml;
gzip_min_length 1024;

location ~ "^/static/(?<hashed_asset>.+\.[0-9a-f]{12}\.[^/]+)$" {
    alias /app/staticfiles/$hashed_asset;
    access_log off;
    add_header Cache-Control "public, max-age=31536000, immutable";
    # A location's add_header drops the inherited ones, and Django's headers never reach static files.
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; frame-ancestors 'none'" always;
    add_header Strict-Transport-Security $govtic_hsts always;
}

location /static/ {
    alias /app/staticfiles/;
    access_log off;
    add_header Cache-Control "public, no-cache";
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; frame-ancestors 'none'" always;
    add_header Strict-Transport-Security $govtic_hsts always;
}

location ~ ^/indicators(?:/|$) {
    add_header Cache-Control "no-store" always;
    add_header Strict-Transport-Security $govtic_hsts always;
    return 404;
}

location ~ ^/(services|processes|suppliers|contracts|guiding-documents|planning|governance|open-data|accessibility)(/.*)?$|^/published-contracts\.csv$ {
    limit_req zone=public_limit burst=30 nodelay;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_hide_header Strict-Transport-Security;
    proxy_cache public_portal;
    proxy_cache_key "internal-indicators-v1:$scheme$request_method$host$request_uri";
    proxy_cache_methods GET HEAD;
    proxy_cache_valid 200 60s;
    proxy_cache_bypass $has_authenticated_session;
    proxy_no_cache $has_authenticated_session $upstream_http_set_cookie;
    proxy_cache_lock on;
    add_header X-Cache-Status $upstream_cache_status always;
    add_header Strict-Transport-Security $govtic_hsts always;
}

location = / {
    limit_req zone=public_limit burst=30 nodelay;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_hide_header Strict-Transport-Security;
    proxy_cache public_portal;
    proxy_cache_key "internal-home-v1:$scheme$request_method$host$request_uri";
    proxy_cache_methods GET HEAD;
    proxy_cache_valid 200 60s;
    proxy_cache_bypass $has_authenticated_session;
    proxy_no_cache $has_authenticated_session $upstream_http_set_cookie;
    proxy_cache_lock on;
    add_header X-Cache-Status $upstream_cache_status always;
    add_header Strict-Transport-Security $govtic_hsts always;
}

location ~ ^/(account/login|account/password/change|admin/login|admin/password_change)/$ {
    limit_req zone=auth_limit burst=10 nodelay;
    client_max_body_size 1m;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 30s;
}

location ~ ^/oauth/(register|token)$ {
    limit_req zone=oauth_limit burst=15 nodelay;
    client_max_body_size 1m;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 30s;
}

location ~ ^/account/(live|ready|health)/$ {
    limit_req zone=public_limit burst=10 nodelay;
    client_max_body_size 1k;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 10s;
}

location ~ ^/(api/v1|manage)/portfolio/acquisition-catalogs/[^/]+/upload/$ {
    limit_req zone=api_limit burst=20 nodelay;
    client_max_body_size 257m;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 120s;
}

location ~ ^/(api/|mcp$|oauth/) {
    limit_req zone=api_limit burst=60 nodelay;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 60s;
}

location / {
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 60s;
}
