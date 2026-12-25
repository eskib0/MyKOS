# 🕸️ `mykos-mesh` — Red Cifrada MyKOS a MyKOS (Fase 1: Modo Espejo)

Bloque completamente aislado en Rust dentro de MyKOS. No modifica ni depende del Gateway Node.js ni del worker Python: se comunica con MyKOS únicamente por `127.0.0.1` (API OpenAI-compatible).

## Arquitectura de Fase 1 (Modo Espejo)

- **Descubrimiento LAN automático (mDNS):** servicio `_mykos-mesh._tcp.local.` con etiqueta `mesh_tag` derivada mediante `BLAKE2b` del PSK (el secreto nunca viaja en claro por la red).
- **Túnel cifrado de extremo a extremo:** protocolo **`Noise_XXpsk3_25519_ChaChaPoly_BLAKE2s`** con secreto compartido (PSK) + autenticación mutua X25519 y *forward secrecy*.
- **Streaming real (SSE):** reenvía respuestas token a token sin búfer intermedio para `/v1/chat/completions`, `/v1/models`, `/api/chat`, etc.
- **Lista blanca estricta de rutas:** el nodo servidor solo acepta rutas de inferencia y salud (`/v1/*`, `/health`, `/api/tags`, `/api/chat`, `/api/generate`). Nunca expone el resto del equipo.

## Compilación

```bash
cd /home/ruben/MyKOS/mesh
cargo build --release
```

El binario queda en `mesh/target/release/mykos-mesh`.

## Uso rápido (2 equipos en LAN)

### 1. En el Nodo Principal (Torre con RTX 5060)

```bash
# Generar identidad y código de invitación de la malla (se guarda en ~/.mykos/mesh/identity.json con permisos 0600)
./target/release/mykos-mesh init --name torre-rtx5060

# Arrancar servidor apuntando a tu motor local (ej. llama.cpp :9931, Strata :18080, Avalon :18081 u Ollama :11434)
./target/release/mykos-mesh server --upstream http://127.0.0.1:9931 --bind 0.0.0.0:19420
```

### 2. En el Nodo Espejo (Portátil u otro PC con MyKOS)

```bash
# Unirse a la malla con el código generado en la torre
./target/release/mykos-mesh init --name portatil --join mykos-mesh1...

# Arrancar el proxy local en Modo Espejo (descubre la torre automáticamente por mDNS)
./target/release/mykos-mesh mirror --listen 127.0.0.1:19421
```

A partir de ahí, el MyKOS del portátil apunta a `http://127.0.0.1:19421` para inferencia (conservando todas sus herramientas locales: archivos, terminal, navegador y Cortex), mientras toda la inferencia viaja cifrada hasta la RTX 5060.

## Comandos disponibles

- `mykos-mesh init [--name <nombre>] [--join <codigo>] [--force]`
- `mykos-mesh server [--bind 0.0.0.0:19420] [--upstream http://127.0.0.1:9931] [--no-mdns]`
- `mykos-mesh mirror [--listen 127.0.0.1:19421] [--peer <ip:puerto>] [--no-mdns]`
- `mykos-mesh discover [--timeout 3]`
- `mykos-mesh status`

## Tests

```bash
cd /home/ruben/MyKOS/mesh
cargo test
```
