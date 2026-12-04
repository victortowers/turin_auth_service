FROM caddy:2

COPY Caddyfile /etc/caddy/Caddyfile
COPY index.html /var/www/html/index.html

EXPOSE 8080

ENTRYPOINT ["caddy"]
CMD ["run", "--config", "/etc/caddy/Caddyfile"]
