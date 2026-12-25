use crate::noise::NoiseStream;
use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};

pub const FRAME_CONTROL: u8 = 0x01;
pub const FRAME_BODY_CHUNK: u8 = 0x02;
pub const MAX_BODY_CHUNK: usize = 32 * 1024;
pub const MAX_REQUEST_BODY_BYTES: usize = 32 * 1024 * 1024; // 32 MiB

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ControlMessage {
    RequestHead {
        method: String,
        path: String,
        headers: Vec<(String, String)>,
    },
    ResponseHead {
        status: u16,
        headers: Vec<(String, String)>,
    },
    BodyEnd,
    Error {
        status: u16,
        message: String,
    },
}

#[derive(Debug)]
pub enum WireFrame {
    Control(ControlMessage),
    BodyChunk(Vec<u8>),
}

pub async fn send_control(stream: &mut NoiseStream, msg: &ControlMessage) -> Result<usize> {
    let json = serde_json::to_vec(msg)?;
    let mut frame = Vec::with_capacity(1 + json.len());
    frame.push(FRAME_CONTROL);
    frame.extend_from_slice(&json);
    stream.write_frame(&frame).await
}

pub async fn send_body_chunk(stream: &mut NoiseStream, data: &[u8]) -> Result<usize> {
    let mut total = 0usize;
    for chunk in data.chunks(MAX_BODY_CHUNK) {
        let mut frame = Vec::with_capacity(1 + chunk.len());
        frame.push(FRAME_BODY_CHUNK);
        frame.extend_from_slice(chunk);
        total += stream.write_frame(&frame).await?;
    }
    Ok(total)
}

pub async fn recv_frame(stream: &mut NoiseStream) -> Result<Option<WireFrame>> {
    let Some(raw) = stream.read_frame().await? else {
        return Ok(None);
    };
    if raw.is_empty() {
        bail!("Frame de protocolo vacío");
    }
    match raw[0] {
        FRAME_CONTROL => {
            let msg: ControlMessage =
                serde_json::from_slice(&raw[1..]).context("ControlMessage JSON inválido")?;
            Ok(Some(WireFrame::Control(msg)))
        }
        FRAME_BODY_CHUNK => Ok(Some(WireFrame::BodyChunk(raw[1..].to_vec()))),
        other => bail!("Tipo de frame desconocido: 0x{other:02x}"),
    }
}

/// Lista blanca estricta heredada de la filosofía de seguridad del Gateway de MyKOS.
/// Solo se permiten rutas de inferencia y estado del motor local.
pub fn is_allowed_inference_path(path_and_query: &str) -> bool {
    let path = path_and_query.split('?').next().unwrap_or("");
    if !path.starts_with('/') || path.contains("..") || path.contains("//") || path.contains('\\') {
        return false;
    }
    matches!(
        path,
        "/health"
            | "/v1/models"
            | "/v1/chat/completions"
            | "/v1/completions"
            | "/v1/embeddings"
            | "/api/tags"
            | "/api/chat"
            | "/api/generate"
            | "/api/show"
            | "/api/ps"
    )
}

pub fn is_hop_by_hop_header(name: &str) -> bool {
    matches!(
        name.to_ascii_lowercase().as_str(),
        "connection"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailers"
            | "transfer-encoding"
            | "upgrade"
            | "host"
            | "content-length"
    )
}
