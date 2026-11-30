client_max_body_size 26m;
server_tokens off;

gzip on;
gzip_static on;
gzip_comp_level 5;
gzip_proxied any;
gzip_vary on;
gzip_types text/plain text/css text/javascript text/csv application/json application/javascript application/xml image/svg+xml font/ttf font/eot application/vnd.ms-fontobject;
gzip_min_length 1024;

open_file_cache max=2000 inactive=60s;
open_file_cache_valid 60s;
open_file_cache_min_uses 2;
open_file_cache_errors off;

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

# Internal-only private media offload triggered by Django's X-Accel-Redirect header.
location /_protected_media/ {
    internal;
    alias /app/private-media/;
    sendfile on;
    tcp_nopush on;
    gzip off;
    gzip_static off;
    open_file_cache off;
    disable_symlinks on;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Content-Security-Policy $upstream_http_content_security_policy always;
    add_header X-Frame-Options $upstream_http_x_frame_options always;
    add_header Permissions-Policy $upstream_http_permissions_policy always;
    add_header Cross-Origin-Opener-Policy $upstream_http_cross_origin_opener_policy always;
    add_header Referrer-Policy $upstream_http_referrer_policy always;
    add_header X-Request-ID $upstream_http_x_request_id always;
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
    proxy_set_header Connection "";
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
    proxy_set_header Connection "";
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
    proxy_set_header Connection "";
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
    proxy_set_header Connection "";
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
    proxy_set_header Connection "";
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
    proxy_set_header Connection "";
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
    proxy_set_header Connection "";
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 60s;
}

location = /jsi18n/ {
    limit_req zone=public_limit burst=30 nodelay;
    # The origin and cache receive the same language and version parameters.
    set $govtic_catalog_args "lang=$arg_lang&v=$arg_v";
    proxy_pass http://govtic_web/jsi18n/?$govtic_catalog_args;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Cookie "";
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_hide_header Set-Cookie;
    proxy_ignore_headers Set-Cookie;
    proxy_hide_header Strict-Transport-Security;
    proxy_cache public_portal;
    proxy_cache_key "jsi18n-v4:$scheme$host$uri?$govtic_catalog_args";
    proxy_cache_methods GET HEAD;
    proxy_cache_valid 200 24h;
    proxy_cache_lock on;
    add_header X-Cache-Status $upstream_cache_status always;
    add_header Strict-Transport-Security $govtic_hsts always;
}

location = /organization-logo/ {
    limit_req zone=public_limit burst=30 nodelay;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Cookie "";
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_hide_header Set-Cookie;
    proxy_ignore_headers Set-Cookie;
    proxy_hide_header Strict-Transport-Security;
    proxy_cache public_portal;
    proxy_cache_key "org-logo-v2:$scheme$host$uri$is_args$arg_v";
    proxy_cache_methods GET HEAD;
    proxy_cache_valid 200 1h;
    proxy_cache_lock on;
    add_header X-Cache-Status $upstream_cache_status always;
    add_header Strict-Transport-Security $govtic_hsts always;
}

location = /manage/search/ {
    limit_req zone=search_limit burst=10 nodelay;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 30s;
}

location / {
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 60s;
}
