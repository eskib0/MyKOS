use axum::body::Body;
use axum::http::{Response, StatusCode};
use axum::routing::{get, post};
use axum::{Json, Router};
use bytes::Bytes;
use mykos_mesh::identity::{MeshIdentity, NOISE_PATTERN};
use mykos_mesh::mirror::serve_mirror_listener;
use mykos_mesh::protocol::is_allowed_inference_path;
use mykos_mesh::server::serve_listener;
use serde_json::{json, Value};
use std::sync::Arc;
use tokio::net::TcpListener;
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;

#[test]
fn identity_join_shares_mesh_tag_with_distinct_keypairs() {
    let server_id = MeshIdentity::generate("torre".into(), None).unwrap();
    let invite = server_id.invite_code();
    let client_id = MeshIdentity::generate("portatil".into(), Some(&invite)).unwrap();

    assert_eq!(server_id.mesh_tag().unwrap(), client_id.mesh_tag().unwrap());
    assert_ne!(
        server_id.public_fingerprint().unwrap(),
        client_id.public_fingerprint().unwrap()
    );
}

#[test]
fn allowlist_blocks_non_inference_paths() {
    assert!(is_allowed_inference_path("/health"));
    assert!(is_allowed_inference_path("/v1/models"));
    assert!(is_allowed_inference_path("/v1/chat/completions"));
    assert!(is_allowed_inference_path("/v1/chat/completions?foo=1"));
    assert!(is_allowed_inference_path("/api/chat"));
    assert!(is_allowed_inference_path("/api/tags"));

    assert!(!is_allowed_inference_path("/etc/passwd"));
    assert!(!is_allowed_inference_path("/v1/../secret"));
    assert!(!is_allowed_inference_path("/api/conversations"));
    assert!(!is_allowed_inference_path("/mykos-control/pty/start"));
    assert!(!is_allowed_inference_path("//v1/models"));
}

async fn spawn_mock_upstream() -> String {
    let app = Router::new()
        .route(
            "/v1/models",
            get(|| async {
                Json(json!({
                    "object": "list",
                    "data": [{ "id": "qwen4-trifecta-128k-mtp", "object": "model" }]
                }))
            }),
        )
        .route(
            "/v1/chat/completions",
            post(|body: Bytes| async move {
                let req_str = String::from_utf8_lossy(&body).to_string();
                let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(8);
                tokio::spawn(async move {
                    let _ = tx
                        .send(Ok(Bytes::from(
                            "data: {\"choices\":[{\"delta\":{\"content\":\"Hola \"}}]}\n\n",
                        )))
                        .await;
                    tokio::time::sleep(std::time::Duration::from_millis(15)).await;
                    let _ = tx
                        .send(Ok(Bytes::from(format!(
                            "data: {{\"choices\":[{{\"delta\":{{\"content\":\"MyKOS\"}}}}],\"echo_len\":{}}}\n\n",
                            req_str.len()
                        ))))
                        .await;
                    let _ = tx.send(Ok(Bytes::from("data: [DONE]\n\n"))).await;
                });
                Response::builder()
                    .status(StatusCode::OK)
                    .header("content-type", "text/event-stream")
                    .body(Body::from_stream(ReceiverStream::new(rx)))
                    .unwrap()
            }),
        );

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });
    format!("http://{addr}")
}

#[tokio::test]
async fn e2e_encrypted_mirror_streaming_and_security() {
    let upstream_url = spawn_mock_upstream().await;

    // Identidades emparejadas con el mismo PSK
    let server_id = Arc::new(MeshIdentity::generate("torre-test".into(), None).unwrap());
    let invite = server_id.invite_code();
    let client_id =
        Arc::new(MeshIdentity::generate("portatil-test".into(), Some(&invite)).unwrap());

    // Levantar servidor Noise
    let server_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let server_addr = server_listener.local_addr().unwrap().to_string();
    tokio::spawn(serve_listener(
        server_listener,
        server_id.clone(),
        upstream_url,
    ));

    // Levantar proxy espejo apuntando al servidor Noise
    let mirror_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mirror_addr = mirror_listener.local_addr().unwrap();
    tokio::spawn(serve_mirror_listener(
        mirror_listener,
        client_id.clone(),
        server_addr.clone(),
    ));

    let http = reqwest::Client::new();

    // 1. GET /v1/models a través del túnel Noise
    let models_resp = http
        .get(format!("http://{mirror_addr}/v1/models"))
        .send()
        .await
        .unwrap();
    assert_eq!(models_resp.status(), 200);
    let models_json: Value = models_resp.json().await.unwrap();
    assert_eq!(models_json["data"][0]["id"], "qwen4-trifecta-128k-mtp");

    // 2. POST /v1/chat/completions con SSE streaming real a través del túnel Noise
    let chat_resp = http
        .post(format!("http://{mirror_addr}/v1/chat/completions"))
        .json(&json!({
            "model": "qwen4-trifecta-128k-mtp",
            "stream": true,
            "messages": [{"role": "user", "content": "hola red mykos"}]
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(chat_resp.status(), 200);
    let sse_text = chat_resp.text().await.unwrap();
    assert!(sse_text.contains("Hola "), "SSE debería contener 'Hola ': {sse_text}");
    assert!(sse_text.contains("MyKOS"), "SSE debería contener 'MyKOS': {sse_text}");
    assert!(sse_text.contains("[DONE]"), "SSE debería contener '[DONE]': {sse_text}");

    // 3. Ruta no permitida bloqueada con 403
    let forbidden = http
        .get(format!("http://{mirror_addr}/api/conversations"))
        .send()
        .await
        .unwrap();
    assert_eq!(forbidden.status(), 403);

    // 4. Endpoint /mesh/status devuelve telemetría real
    let status: Value = http
        .get(format!("http://{mirror_addr}/mesh/status"))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(status["ok"], true);
    assert_eq!(status["cipher"], NOISE_PATTERN);
    assert!(status["requests_total"].as_u64().unwrap() >= 2);
    assert!(status["bytes_tx"].as_u64().unwrap() > 0);
    assert!(status["bytes_rx"].as_u64().unwrap() > 0);

    // 5. Intruso con PSK distinto es rechazado durante handshake Noise
    let rogue_id = Arc::new(MeshIdentity::generate("intruso".into(), None).unwrap());
    let rogue_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let rogue_addr = rogue_listener.local_addr().unwrap();
    tokio::spawn(serve_mirror_listener(
        rogue_listener,
        rogue_id,
        server_addr,
    ));

    let rogue_resp = http
        .get(format!("http://{rogue_addr}/v1/models"))
        .send()
        .await
        .unwrap();
    assert_eq!(rogue_resp.status(), 502);
}
