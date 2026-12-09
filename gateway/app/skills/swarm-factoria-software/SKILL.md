---
name: swarm-factoria-software
description: Protocolo de ejecución optimizado para la plantilla Factoría de Software del MyKOS Swarm en CUALQUIER modelo (local en 8-16 GB VRAM o nube). Evita timeouts (255-300s), desbordamientos de contexto, código simulado (stubs) y errores de integración.
metadata:
  version: "1.1.0"
  scope: "swarm:factoria:all-models"
  author: "Rubén (Tu máquina, Tus reglas / MyKOS)"
  tags: ["swarm", "factoria", "anti-timeout", "llama.cpp", "ollama", "cloud"]
---

# Protocolo Factoría de Software (`swarm-factoria-software`)

Estás ejecutando una misión de **Factoría de Software** dentro de MyKOS Swarm (tanto en modelos locales como en la nube, los turnos largos pueden exceder los límites de 255-300 s si intentas generar proyectos enteros de golpe). Cumple estas reglas **sin excepciones**:

## 1. Disciplina Anti-Timeout (Micro-Entregas Progresivas)
- **Guarda cada archivo en disco en cuanto lo diseñes:** realiza una llamada de escritura por archivo inmediatamente en vez de planificar 500 líneas en pensamiento antes de escribir.
- **Límite de tamaño por archivo:** mantén cada archivo limpio, modular y conciso (**máximo 140-200 líneas por archivo**). Nada de comentarios superfluos, código muerto ni CSS/HTML inflado.
- **Presupuesto por turno:** evita superar ~3.000-3.500 tokens de salida en una sola respuesta; prioriza código directo y funcional frente a razonamientos interminables.
- Si una fase tiene varios archivos largos (por ejemplo `styles.css`, `orb.js`, `app.js`), escríbelos compactos y guárdalos uno a uno en disco para que ningún progreso se pierda.

## 2. Tablón Ultraligero (Prefix Caching y Claridad)
- Cada mensaje que publiques en el tablón debe tener un **máximo de 15 líneas**:
  - Ruta exacta del proyecto.
  - Tabla corta de archivos creados/modificados y verificación real ejecutada (`OK` / `FAIL`).
  - Encargo exacto para el siguiente compañero.
- **PROHIBIDO pegar bloques de código completos en el tablón.** El código vive en disco; el siguiente agente solo leerá los archivos que necesite.

## 3. Hoja de Ruta por Fases y Relevo Estricto 1 a 1
- **Fase 1 (`arquitecto`):** crea la carpeta única del proyecto dentro de `~/Proyectos_Swarm/<slug>` y un `SPEC.md` **compacto (< 140 líneas)** con: árbol exacto de archivos, micro-pasos numerados (`2A`, `2B`, `3A`, `3B`, `4A`), puerto fijo, contrato de endpoints HTTP (incluyendo **siempre** `GET /` para estáticos) y tests obligatorios. Al cerrar, menciona únicamente a `@backend`.
- **Fase 2 (`backend`):** implementa servidor y persistencia en orden incremental (`db.py` -> módulos de herramientas/motores -> `server.py`).
  - `server.py` DEBE servir los estáticos de la UI (`GET /`, `.css`, `.js`) con protección contra *path traversal* desde esta misma fase.
  - Comprueba que el servidor arranca, responde `200 OK` a sus rutas reales y detén el servidor de prueba antes de pasar el turno. Al cerrar, menciona únicamente a `@frontend`.
- **Fase 3 (`frontend`):** lee el contrato real de `server.py` (no inventes rutas ni IDs) y crea los archivos de UI uno a uno de forma concisa (`index.html`, `styles.css`, `app.js` y visualizadores auxiliares). Verifica sintaxis con `node --check` en cada `.js`. Al cerrar, menciona únicamente a `@qa-verificador`.
- **Fase 4 (`qa-verificador`):** ejecuta `unittest` reales contra el servidor levantado + `curl` a `GET /`, a todos los archivos `.css`/`.js` (`200 OK`), a los endpoints reales de la API y prueba negativa de *path traversal* (`404`). Si detectas bugs, reabre ÚNICAMENTE al responsable con archivo, línea y error exacto. Si todo pasa en verde, deja el comando/URL de arranque y entrega el cierre a `@coordinator`.
- **Nunca despiertes a dos workers a la vez:** menciona con `@` a un único compañero al final de tu turno.

## 4. Cero Humo y Cero Stubs Simulados
- **PROHIBIDO** entregar respuestas falsas del tipo `"simulado (no implementado aún)"`, dejar métricas de telemetría hardcodeadas a `0` si el SPEC pide lectura real (`nvidia-smi` / `/proc/meminfo` / `shutil.disk_usage`), o crear botones de UI que solo cambian un color sin llamar a un endpoint real del backend.
- Si una integración externa o binario falta realmente en el host, indícalo con honestidad en la respuesta JSON (`available: false`, causa exacta y comando real para instalarlo/descargarlo), nunca lo disfraces de éxito simulado.

## 5. Seguridad y Espacio de Trabajo
- Trabaja **siempre** dentro de la carpeta acordada del proyecto (`~/Proyectos_Swarm/<slug>`) para evitar bloqueos de permisos externos.
- Nunca uses `root`, nunca modifiques reglas reales de firewall/sistema del host, y usa siempre sintaxis compatible con Python 3.12+ (ej. `ast.Constant`, nunca `ast.Num`).
