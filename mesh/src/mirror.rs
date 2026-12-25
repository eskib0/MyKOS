use crate::discovery::discover_peers;
use crate::identity::{MeshIdentity, NOISE_PATTERN};
use crate::noise::NoiseStream;
use crate::protocol::{
    is_allowed_inference_path, is_hop_by_hop_header, recv_frame, send_body_chunk, send_control,
    ControlMessage, WireFrame, MAX_REQUEST_BODY_BYTES,
};
use anyhow::{anyhow, Context, Result};
use axum::body::{to_bytes, Body};
use axum::extract::State;
use axum::http::{HeaderName, HeaderValue, Request, Response, StatusCode};
use axum::response::IntoResponse;
use axum::routing::get;
use axum::{Json, Router};
use bytes::Bytes;
use serde_json::json;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;
use tracing::{info, warn};

#[derive(Debug, Clone)]
pub struct MirrorConfig {
    pub listen: SocketAddr,
    pub peer: Option<String>,
    pub enable_mdns: bool,
    pub discovery_timeout_secs: u64,
}

struct MirrorState {
    identity: Arc<MeshIdentity>,
    peer_addr: String,
    mesh_tag: String,
    requests_total: AtomicU64,
    bytes_tx: AtomicU64,
    bytes_rx: AtomicU64,
}

pub async fn run_mirror(identity: MeshIdentity, config: MirrorConfig) -> Result<()> {
    let mesh_tag = identity.mesh_tag()?;
    let peer_addr = match config.peer {
        Some(explicit) => explicit,
        None => {
            if !config.enable_mdns {
                return Err(anyhow!(
                    "Debes indicar --peer <ip:puerto> cuando --no-mdns está activo"
                ));
            }
            info!(
                mesh_tag = %mesh_tag,
                timeout_secs = config.discovery_timeout_secs,
                "Buscando nodo principal MyKOS en la LAN vía mDNS…"
            );
            let tag_clone = mesh_tag.clone();
            let timeout = Duration::from_secs(config.discovery_timeout_secs.max(1));
            let peers =
                tokio::task::spawn_blocking(move || discover_peers(timeout, Some(&tag_clone)))
                    .await??;
            let matched = peers
                .into_iter()
                .find(|p| p.matches_mesh && p.role == "server")
                .ok_or_else(|| {
                    anyhow!(
                        "No se encontró ningún servidor mykos-mesh en la LAN con mesh_tag={mesh_tag}. \
                         Comprueba que el servidor esté activo o pasa --peer <ip:puerto>."
                    )
                })?;
            info!(
                node = %matched.node_name,
                addr = %matched.socket_addr(),
                "Nodo principal descubierto automáticamente"
            );
            matched.socket_addr()
        }
    };

    if !config.listen.ip().is_loopback() {
        warn!(
            listen = %config.listen,
            "Atención: el proxy espejo está escuchando fuera de 127.0.0.1"
        );
    }

    let listener = TcpListener::bind(config.listen)
        .await
        .with_context(|| format!("No se pudo enlazar proxy espejo en {}", config.listen))?;
    let actual_addr = listener.local_addr()?;

    info!(
        listen = %actual_addr,
        peer = %peer_addr,
        mesh_tag = %mesh_tag,
        "Modo Espejo mykos-mesh activo (apunta tu MyKOS local a http://{actual_addr})"
    );

    serve_mirror_listener(listener, Arc::new(identity), peer_addr).await
}

pub async fn serve_mirror_listener(
    listener: TcpListener,
    identity: Arc<MeshIdentity>,
    peer_addr: String,
) -> Result<()> {
    let mesh_tag = identity.mesh_tag()?;
    let state = Arc::new(MirrorState {
        identity,
        peer_addr,
        mesh_tag,
        requests_total: AtomicU64::new(0),
        bytes_tx: AtomicU64::new(0),
        bytes_rx: AtomicU64::new(0),
    });

    let app = Router::new()
        .route("/mesh/status", get(handle_mesh_status))
        .fallback(handle_proxy_request)
        .with_state(state);

    axum::serve(listener, app).await?;
    Ok(())
}

async fn handle_mesh_status(State(state): State<Arc<MirrorState>>) -> impl IntoResponse {
    let fp = state
        .identity
        .public_fingerprint()
        .unwrap_or_else(|_| "unknown".to_string());
    Json(json!({
        "ok": true,
        "mode": "mirror",
        "node_name": state.identity.node_name,
        "public_fingerprint": fp,
        "mesh_tag": state.mesh_tag,
        "peer": state.peer_addr,
        "cipher": NOISE_PATTERN,
        "requests_total": state.requests_total.load(Ordering::Relaxed),
        "bytes_tx": state.bytes_tx.load(Ordering::Relaxed),
        "bytes_rx": state.bytes_rx.load(Ordering::Relaxed),
    }))
}

async fn handle_proxy_request(
    State(state): State<Arc<MirrorState>>,
    req: Request<Body>,
) -> Response<Body> {
    let method = req.method().as_str().to_string();
    let path_and_query = req
        .uri()
        .path_and_query()
        .map(|pq| pq.as_str().to_string())
        .unwrap_or_else(|| "/".to_string());

    if !is_allowed_inference_path(&path_and_query) {
        return json_error(
            StatusCode::FORBIDDEN,
            format!("Ruta no permitida por mykos-mesh: {path_and_query}"),
        );
    }

    let headers: Vec<(String, String)> = req
        .headers()
        .iter()
        .filter(|(name, _)| !is_hop_by_hop_header(name.as_str()))
        .filter_map(|(name, val)| {
            val.to_str()
                .ok()
                .map(|s| (name.as_str().to_string(), s.to_string()))
        })
        .collect();

    let body_bytes = match to_bytes(req.into_body(), MAX_REQUEST_BODY_BYTES).await {
        Ok(b) => b,
        Err(err) => {
            return json_error(
                StatusCode::PAYLOAD_TOO_LARGE,
                format!("Cuerpo de petición inválido o demasiado grande: {err}"),
            );
        }
    };

    state.requests_total.fetch_add(1, Ordering::Relaxed);

    // Abrir túnel cifrado Noise hacia el nodo principal
    let tcp = match TcpStream::connect(&state.peer_addr).await {
        Ok(s) => s,
        Err(err) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                format!("No se pudo conectar al nodo principal {}: {err}", state.peer_addr),
            );
        }
    };

    let mut noise = match NoiseStream::connect(tcp, &state.identity).await {
        Ok(n) => n,
        Err(err) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                format!("Fallo de autenticación Noise con {}: {err:#}", state.peer_addr),
            );
        }
    };

    // Enviar RequestHead + body + BodyEnd
    let head_sent = match send_control(
        &mut noise,
        &ControlMessage::RequestHead {
            method,
            path: path_and_query,
            headers,
        },
    )
    .await
    {
        Ok(n) => n,
        Err(err) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                format!("Error enviando cabecera por el túnel: {err:#}"),
            );
        }
    };
    state.bytes_tx.fetch_add(head_sent as u64, Ordering::Relaxed);

    if !body_bytes.is_empty() {
        match send_body_chunk(&mut noise, &body_bytes).await {
            Ok(n) => {
                state.bytes_tx.fetch_add(n as u64, Ordering::Relaxed);
            }
            Err(err) => {
                return json_error(
                    StatusCode::BAD_GATEWAY,
                    format!("Error enviando cuerpo por el túnel: {err:#}"),
                );
            }
        }
    }

    if let Err(err) = send_control(&mut noise, &ControlMessage::BodyEnd).await {
        return json_error(
            StatusCode::BAD_GATEWAY,
            format!("Error cerrando petición en el túnel: {err:#}"),
        );
    }

    // Esperar ResponseHead (o Error)
    let (status_code, resp_headers) = match recv_frame(&mut noise).await {
        Ok(Some(WireFrame::Control(ControlMessage::ResponseHead { status, headers }))) => {
            (status, headers)
        }
        Ok(Some(WireFrame::Control(ControlMessage::Error { status, message }))) => {
            let code = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY);
            return json_error(code, message);
        }
        Ok(other) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                format!("Respuesta inesperada del nodo principal: {other:?}"),
            );
        }
        Err(err) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                format!("Error leyendo respuesta cifrada: {err:#}"),
            );
        }
    };

    // Streaming real de respuesta al cliente local (compatible con SSE token a token)
    let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(32);
    let state_bg = state.clone();
    tokio::spawn(async move {
        loop {
            match recv_frame(&mut noise).await {
                Ok(Some(WireFrame::BodyChunk(chunk))) => {
                    state_bg
                        .bytes_rx
                        .fetch_add(chunk.len() as u64, Ordering::Relaxed);
                    if tx.send(Ok(Bytes::from(chunk))).await.is_err() {
                        break;
                    }
                }
                Ok(Some(WireFrame::Control(ControlMessage::BodyEnd))) | Ok(None) => break,
                Ok(Some(WireFrame::Control(ControlMessage::Error { message, .. }))) => {
                    let _ = tx
                        .send(Err(std::io::Error::new(
                            std::io::ErrorKind::BrokenPipe,
                            message,
                        )))
                        .await;
                    break;
                }
                Ok(Some(_)) => {}
                Err(err) => {
                    let _ = tx
                        .send(Err(std::io::Error::new(
                            std::io::ErrorKind::BrokenPipe,
                            err.to_string(),
                        )))
                        .await;
                    break;
                }
            }
        }
    });

    let mut builder =
        Response::builder().status(StatusCode::from_u16(status_code).unwrap_or(StatusCode::OK));
    for (k, v) in resp_headers {
        if let (Ok(name), Ok(val)) = (
            HeaderName::from_bytes(k.as_bytes()),
            HeaderValue::from_str(&v),
        ) {
            if !is_hop_by_hop_header(name.as_str()) {
                builder = builder.header(name, val);
            }
        }
    }

    builder
        .body(Body::from_stream(ReceiverStream::new(rx)))
        .unwrap_or_else(|_| json_error(StatusCode::INTERNAL_SERVER_ERROR, "Error montando respuesta".into()))
}

fn json_error(status: StatusCode, message: String) -> Response<Body> {
    let payload = json!({ "error": message }).to_string();
    Response::builder()
        .status(status)
        .header("content-type", "application/json")
        .body(Body::from(payload))
        .unwrap()
}
