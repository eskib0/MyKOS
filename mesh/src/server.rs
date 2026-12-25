use crate::discovery::MdnsAnnouncer;
use crate::identity::MeshIdentity;
use crate::noise::NoiseStream;
use crate::protocol::{
    is_allowed_inference_path, is_hop_by_hop_header, recv_frame, send_body_chunk, send_control,
    ControlMessage, WireFrame, MAX_REQUEST_BODY_BYTES,
};
use anyhow::{anyhow, Context, Result};
use futures_util::StreamExt;
use reqwest::Method;
use std::net::SocketAddr;
use std::sync::Arc;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::Semaphore;
use tracing::{error, info, warn};

pub const MAX_CONCURRENT_TUNNELS: usize = 64;

#[derive(Debug, Clone)]
pub struct ServerConfig {
    pub bind: SocketAddr,
    pub upstream: String,
    pub enable_mdns: bool,
}

pub async fn run_server(identity: MeshIdentity, config: ServerConfig) -> Result<()> {
    let listener = TcpListener::bind(config.bind)
        .await
        .with_context(|| format!("No se pudo enlazar servidor Noise en {}", config.bind))?;
    let local_addr = listener.local_addr()?;

    let mesh_tag = identity.mesh_tag()?;
    let _mdns_guard = if config.enable_mdns {
        match MdnsAnnouncer::start(&identity.node_name, local_addr.port(), &mesh_tag, "server") {
            Ok(guard) => {
                info!(
                    node = %identity.node_name,
                    port = local_addr.port(),
                    mesh_tag = %mesh_tag,
                    "Anunciando nodo principal en LAN vía mDNS"
                );
                Some(guard)
            }
            Err(err) => {
                warn!("No se pudo iniciar anuncio mDNS (continuando sin mDNS): {err}");
                None
            }
        }
    } else {
        None
    };

    info!(
        listen = %local_addr,
        upstream = %config.upstream,
        mesh_tag = %mesh_tag,
        "Nodo principal mykos-mesh listo (túnel Noise_XXpsk3)"
    );

    serve_listener(listener, Arc::new(identity), config.upstream).await
}

pub async fn serve_listener(
    listener: TcpListener,
    identity: Arc<MeshIdentity>,
    upstream: String,
) -> Result<()> {
    let upstream_base = upstream.trim_end_matches('/').to_string();
    let http = reqwest::Client::builder()
        .pool_idle_timeout(std::time::Duration::from_secs(60))
        .build()
        .context("Error creando cliente HTTP upstream")?;
    let limiter = Arc::new(Semaphore::new(MAX_CONCURRENT_TUNNELS));

    loop {
        let (tcp, peer_addr) = listener.accept().await?;
        let permit = match limiter.clone().try_acquire_owned() {
            Ok(p) => p,
            Err(_) => {
                warn!(%peer_addr, "Límite de túneles concurrentes alcanzado, rechazando conexión");
                drop(tcp);
                continue;
            }
        };

        let id = identity.clone();
        let client = http.clone();
        let base = upstream_base.clone();

        tokio::spawn(async move {
            let _permit = permit;
            if let Err(err) = handle_connection(tcp, peer_addr, &id, &client, &base).await {
                warn!(%peer_addr, "Conexión cerrada: {err:#}");
            }
        });
    }
}

async fn handle_connection(
    tcp: TcpStream,
    peer_addr: SocketAddr,
    identity: &MeshIdentity,
    http: &reqwest::Client,
    upstream_base: &str,
) -> Result<()> {
    let mut noise = NoiseStream::accept(tcp, identity).await?;
    let peer_fp = noise.peer_fingerprint().to_string();
    info!(%peer_addr, peer_fp = %peer_fp, "Túnel Noise autenticado");

    // Leer cabecera de petición
    let (method, path, headers) = match recv_frame(&mut noise).await? {
        Some(WireFrame::Control(ControlMessage::RequestHead {
            method,
            path,
            headers,
        })) => (method, path, headers),
        Some(other) => {
            let _ = send_control(
                &mut noise,
                &ControlMessage::Error {
                    status: 400,
                    message: format!("Se esperaba RequestHead, recibido: {other:?}"),
                },
            )
            .await;
            return Ok(());
        }
        None => return Ok(()),
    };

    // Validar lista blanca estricta de rutas
    if !is_allowed_inference_path(&path) {
        warn!(%peer_addr, peer_fp = %peer_fp, path = %path, "Ruta bloqueada por lista blanca");
        let _ = send_control(
            &mut noise,
            &ControlMessage::Error {
                status: 403,
                message: format!("Ruta no permitida en mykos-mesh: {path}"),
            },
        )
        .await;
        return Ok(());
    }

    // Leer cuerpo completo de la petición (acotado)
    let mut req_body = Vec::new();
    loop {
        match recv_frame(&mut noise).await? {
            Some(WireFrame::BodyChunk(chunk)) => {
                if req_body.len() + chunk.len() > MAX_REQUEST_BODY_BYTES {
                    let _ = send_control(
                        &mut noise,
                        &ControlMessage::Error {
                            status: 413,
                            message: "Cuerpo de petición demasiado grande (> 32 MiB)".to_string(),
                        },
                    )
                    .await;
                    return Ok(());
                }
                req_body.extend_from_slice(&chunk);
            }
            Some(WireFrame::Control(ControlMessage::BodyEnd)) => break,
            Some(other) => {
                let _ = send_control(
                    &mut noise,
                    &ControlMessage::Error {
                        status: 400,
                        message: format!("Frame inesperado durante cuerpo de petición: {other:?}"),
                    },
                )
                .await;
                return Ok(());
            }
            None => return Err(anyhow!("EOF prematuro leyendo cuerpo de petición")),
        }
    }

    let req_method = Method::from_bytes(method.as_bytes()).unwrap_or(Method::POST);
    let url = format!("{upstream_base}{path}");
    let mut builder = http.request(req_method, &url);
    for (k, v) in headers {
        if !is_hop_by_hop_header(&k) {
            builder = builder.header(k, v);
        }
    }
    if !req_body.is_empty() {
        builder = builder.body(req_body);
    }

    let resp = match builder.send().await {
        Ok(r) => r,
        Err(err) => {
            error!(%url, "Error conectando al motor local upstream: {err}");
            let _ = send_control(
                &mut noise,
                &ControlMessage::Error {
                    status: 502,
                    message: format!("Motor local upstream no disponible ({url}): {err}"),
                },
            )
            .await;
            return Ok(());
        }
    };

    let status = resp.status().as_u16();
    let resp_headers: Vec<(String, String)> = resp
        .headers()
        .iter()
        .filter(|(name, _)| !is_hop_by_hop_header(name.as_str()))
        .filter_map(|(name, val)| {
            val.to_str()
                .ok()
                .map(|s| (name.as_str().to_string(), s.to_string()))
        })
        .collect();

    send_control(
        &mut noise,
        &ControlMessage::ResponseHead {
            status,
            headers: resp_headers,
        },
    )
    .await?;

    // Reenvío en streaming real chunk-a-chunk (soporte SSE sin latencia añadida)
    let mut body_stream = resp.bytes_stream();
    while let Some(item) = body_stream.next().await {
        match item {
            Ok(bytes) => {
                if !bytes.is_empty() {
                    send_body_chunk(&mut noise, &bytes).await?;
                }
            }
            Err(err) => {
                warn!(%url, "Error leyendo stream upstream: {err}");
                let _ = send_control(
                    &mut noise,
                    &ControlMessage::Error {
                        status: 502,
                        message: format!("Stream upstream interrumpido: {err}"),
                    },
                )
                .await;
                return Ok(());
            }
        }
    }

    send_control(&mut noise, &ControlMessage::BodyEnd).await?;
    Ok(())
}
