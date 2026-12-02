# Standalone WARP & sing-box Proxy Units

Managed systemd unit definitions and helper scripts for standalone proxies that run independently of the main `auto-switch-ip` daemon:

- `units/warp-usque.service`: MASQUE/QUIC WARP SOCKS5 (`127.0.0.1:2085`, runtime `/home/ubuntu/warp`)
- `units/warp-node.service`: Standalone WARP node SOCKS5 (`127.0.0.1:2086`, runtime `/home/ubuntu/warp-node`)
- `units/sing-box.service` + `units/sing-box.service.d/`: Runner sing-box proxy (`User=sing-box`, runtime `/opt/sing-box`)
- `sing-box/`: `gen_sb_config.py`, `refresh.sh`, and `tools/`

Binaries (`sing-box`, `usque`) and secrets/configs (`config.json`, `sub.url`, `clash.secret`) remain on-host only and are not tracked in Git.
