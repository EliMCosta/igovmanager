client_max_body_size 20m;
server_tokens off;

gzip on;
gzip_types text/plain text/css application/json application/javascript image/svg+xml;
gzip_min_length 1024;

location /static/ {
    alias /app/staticfiles/;
    access_log off;
    expires 1y;
    add_header Cache-Control "public, immutable";
}

location ~ ^/(servicos|fornecedores|contratos|indicadores|governanca)(/.*)?$|^/contratos-publicados\.csv$ {
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_cache public_portal;
    proxy_cache_key "$scheme$request_method$host$request_uri";
    proxy_cache_methods GET HEAD;
    proxy_cache_valid 200 60s;
    proxy_cache_bypass $has_authenticated_session;
    proxy_no_cache $has_authenticated_session $upstream_http_set_cookie;
    proxy_cache_background_update on;
    proxy_cache_lock on;
    add_header X-Cache-Status $upstream_cache_status always;
}

location = / {
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_cache public_portal;
    proxy_cache_valid 200 60s;
    proxy_cache_bypass $has_authenticated_session;
    proxy_no_cache $has_authenticated_session $upstream_http_set_cookie;
    proxy_cache_background_update on;
    proxy_cache_lock on;
    add_header X-Cache-Status $upstream_cache_status always;
}

location /api/ {
    limit_req zone=api_limit burst=60 nodelay;
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 60s;
}

location / {
    proxy_pass http://govtic_web;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $govtic_forwarded_proto;
    proxy_read_timeout 60s;
}
