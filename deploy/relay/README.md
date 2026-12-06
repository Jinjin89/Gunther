# Self-host a Gunther relay

The relay forwards a phone’s HTTPS connection to the paired desktop. Caddy handles TLS for the desktop’s control connection. The phone’s TLS session passes through Chisel to Gunther and uses the workspace CA from the pairing bundle.

## Start the relay

1. Copy this directory to a VPS with Docker and Docker Compose 2.17 or newer. Point the relay DNS name at the VPS and allow TCP ports 80, 443, and 6100 through the firewall. For the dedicated phone port, use the host firewall to cap concurrent TCP connections per source address, for example with nftables `ct count` in the chain that filters Docker's published ports.
2. From this directory, create a private `.env` and replace the domain with your DNS name.

   ```sh
   umask 077
   cp .env.example .env
   chmod 600 .env
   openssl rand -hex 32 > relay-token.txt
   chmod 600 relay-token.txt
   # Set RELAY_DOMAIN in .env before starting the relay.
   docker compose up -d
   ```

3. Open **Settings → Devices** on the desktop. Enter `https://relay.yourdomain.com` as the relay server URL, paste the token from `relay-token.txt` into the relay token field, and save. Leave the public phone URL blank to use port 6100 on that hostname. Pair the phone using the desktop’s pairing code. The desktop opens pairing for two minutes by default. The API allows a maximum of five minutes.

Installed Gunther builds use their bundled Chisel client. For local development, run `node scripts/prepare-chisel.mjs` from the repository root. A development backend can also use `GUNTHER_CHISEL_BIN` to point to a local executable or find `chisel` on `PATH`.

The reverse listener appears on the VPS after the desktop connects. Keep the token private. To rotate it, replace the contents of `relay-token.txt`, run `docker compose up -d --force-recreate chisel`, and save the new token on the desktop.

Chisel authorizes the single reverse listener port specified by `PHONE_PORT`. Gunther configures the client destination as `127.0.0.1:8788`, where the device-only gateway serves its own TLS. Chisel’s reverse ACL has access to the VPS listener address, so enforcement of the destination belongs to the desktop client. [Chisel reverse permission check](https://github.com/jpillora/chisel/blob/v1.12.0/share/settings/remote.go#L211-L220)

## Use a different phone port

Choose a `PHONE_PORT` from 1024 through 65535. Chisel uses 8080 for its internal control listener. Open the chosen port in the firewall and run `docker compose up -d`. In desktop Settings, set the public phone URL to the HTTPS origin with that port, such as `https://relay.yourdomain.com:8443`.

## Share public port 443

Point both relay hostnames in [the Nginx example](nginx-sni-443.conf.example) at the VPS. Move the existing HTTPS listener behind Nginx’s stream proxy and update the example’s default backend to match it. Keep `PHONE_PORT=6100` and add these bindings in `.env` before running `docker compose up -d` again.

```dotenv
CADDY_HTTPS_BIND=127.0.0.1:9443
PHONE_BIND=127.0.0.1
```

If port 80 already belongs to your web server, publish Caddy’s HTTP listener with `CADDY_HTTP_BIND=127.0.0.1:9080`. Nginx passes the relay hostname’s TLS through to Caddy on public port 443 so Caddy can complete TLS-ALPN certificate validation. Leave the relay server URL on the relay hostname and set the desktop’s public phone URL to `https://phone.relay.yourdomain.com`. The phone now uses public port 443 and Gunther still binds the reverse listener on 6100.

Nginx routes the phone hostname through `127.0.0.1:6101`, which allows up to 64 concurrent phone connections in total. Existing HTTPS sites and the relay control hostname bypass that listener. For a per-IP limit, use a dedicated public phone port with a host firewall rule such as nftables `ct count`. Apply a per-IP limit to the shared port only if you want it to cover every hostname on that port.
