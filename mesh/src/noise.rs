use crate::identity::{fingerprint_bytes, MeshIdentity, NOISE_PATTERN};
use anyhow::{anyhow, bail, Context, Result};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::time::timeout;

/// Tamaño máximo de mensaje Noise (especificación Noise: 65535 bytes incluyendo tag AEAD de 16 bytes).
pub const MAX_NOISE_PACKET: usize = 65535;
pub const MAX_PLAINTEXT_FRAME: usize = 65000;
pub const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);

pub struct NoiseStream {
    stream: TcpStream,
    transport: snow::TransportState,
    peer_fingerprint: String,
    read_buf: Vec<u8>,
    write_buf: Vec<u8>,
}

impl NoiseStream {
    /// Handshake Noise XXpsk3 como iniciador (cliente / Modo Espejo).
    pub async fn connect(mut stream: TcpStream, identity: &MeshIdentity) -> Result<Self> {
        let _ = stream.set_nodelay(true);
        let priv_key = identity.private_key_bytes()?;
        let psk = identity.psk_bytes()?;

        let mut hs = snow::Builder::new(NOISE_PATTERN.parse()?)
            .local_private_key(&priv_key)
            .psk(3, &psk)
            .build_initiator()
            .context("Error inicializando Noise initiator")?;

        let mut out = vec![0u8; MAX_NOISE_PACKET];
        let mut inp = vec![0u8; MAX_NOISE_PACKET];

        timeout(HANDSHAKE_TIMEOUT, async {
            // -> e
            let n = hs.write_message(&[], &mut out)?;
            write_raw_frame(&mut stream, &out[..n]).await?;

            // <- e, ee, s, es
            let msg = read_raw_frame(&mut stream).await?;
            hs.read_message(&msg, &mut inp)?;

            // -> s, se, psk
            let n = hs.write_message(&[], &mut out)?;
            write_raw_frame(&mut stream, &out[..n]).await?;
            Ok::<(), anyhow::Error>(())
        })
        .await
        .map_err(|_| anyhow!("Timeout durante handshake Noise con el servidor"))??;

        let remote_pk = hs
            .get_remote_static()
            .ok_or_else(|| anyhow!("El servidor no presentó clave estática Noise"))?;
        let peer_fingerprint = fingerprint_bytes(remote_pk);
        let transport = hs
            .into_transport_mode()
            .context("Error pasando Noise initiator a modo transporte")?;

        Ok(Self {
            stream,
            transport,
            peer_fingerprint,
            read_buf: vec![0u8; MAX_NOISE_PACKET],
            write_buf: vec![0u8; MAX_NOISE_PACKET],
        })
    }

    /// Handshake Noise XXpsk3 como respondedor (servidor / Nodo Principal).
    pub async fn accept(mut stream: TcpStream, identity: &MeshIdentity) -> Result<Self> {
        let _ = stream.set_nodelay(true);
        let priv_key = identity.private_key_bytes()?;
        let psk = identity.psk_bytes()?;

        let mut hs = snow::Builder::new(NOISE_PATTERN.parse()?)
            .local_private_key(&priv_key)
            .psk(3, &psk)
            .build_responder()
            .context("Error inicializando Noise responder")?;

        let mut out = vec![0u8; MAX_NOISE_PACKET];
        let mut inp = vec![0u8; MAX_NOISE_PACKET];

        timeout(HANDSHAKE_TIMEOUT, async {
            // <- e
            let msg1 = read_raw_frame(&mut stream).await?;
            hs.read_message(&msg1, &mut inp)?;

            // -> e, ee, s, es
            let n = hs.write_message(&[], &mut out)?;
            write_raw_frame(&mut stream, &out[..n]).await?;

            // <- s, se, psk
            let msg3 = read_raw_frame(&mut stream).await?;
            hs.read_message(&msg3, &mut inp)?;
            Ok::<(), anyhow::Error>(())
        })
        .await
        .map_err(|_| anyhow!("Timeout durante handshake Noise con el cliente"))??;

        let remote_pk = hs
            .get_remote_static()
            .ok_or_else(|| anyhow!("El cliente no presentó clave estática Noise"))?;
        let peer_fingerprint = fingerprint_bytes(remote_pk);
        let transport = hs
            .into_transport_mode()
            .context("Error pasando Noise responder a modo transporte")?;

        Ok(Self {
            stream,
            transport,
            peer_fingerprint,
            read_buf: vec![0u8; MAX_NOISE_PACKET],
            write_buf: vec![0u8; MAX_NOISE_PACKET],
        })
    }

    pub fn peer_fingerprint(&self) -> &str {
        &self.peer_fingerprint
    }

    /// Cifra y envía un frame de hasta `MAX_PLAINTEXT_FRAME` bytes.
    pub async fn write_frame(&mut self, plaintext: &[u8]) -> Result<usize> {
        if plaintext.len() > MAX_PLAINTEXT_FRAME {
            bail!(
                "Frame demasiado grande ({} > {})",
                plaintext.len(),
                MAX_PLAINTEXT_FRAME
            );
        }
        let n = self
            .transport
            .write_message(plaintext, &mut self.write_buf)
            .context("Error cifrando frame Noise")?;
        write_raw_frame(&mut self.stream, &self.write_buf[..n]).await?;
        Ok(n)
    }

    /// Lee y descifra el siguiente frame Noise. Devuelve `Ok(None)` en EOF limpio.
    pub async fn read_frame(&mut self) -> Result<Option<Vec<u8>>> {
        let mut len_buf = [0u8; 2];
        match self.stream.read_exact(&mut len_buf).await {
            Ok(_) => {}
            Err(err) if err.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
            Err(err) => return Err(err.into()),
        }
        let ct_len = u16::from_be_bytes(len_buf) as usize;
        if ct_len == 0 || ct_len > MAX_NOISE_PACKET {
            bail!("Longitud de paquete Noise inválida: {ct_len}");
        }
        let mut ct = vec![0u8; ct_len];
        self.stream.read_exact(&mut ct).await?;
        let n = self
            .transport
            .read_message(&ct, &mut self.read_buf)
            .context("Error descifrando frame Noise (¿PSK o integridad inválida?)")?;
        Ok(Some(self.read_buf[..n].to_vec()))
    }
}

async fn write_raw_frame(stream: &mut TcpStream, data: &[u8]) -> Result<()> {
    if data.len() > MAX_NOISE_PACKET {
        bail!("Paquete Noise excede {MAX_NOISE_PACKET} bytes");
    }
    let len = (data.len() as u16).to_be_bytes();
    stream.write_all(&len).await?;
    stream.write_all(data).await?;
    stream.flush().await?;
    Ok(())
}

async fn read_raw_frame(stream: &mut TcpStream) -> Result<Vec<u8>> {
    let mut len_buf = [0u8; 2];
    stream.read_exact(&mut len_buf).await?;
    let len = u16::from_be_bytes(len_buf) as usize;
    if len == 0 || len > MAX_NOISE_PACKET {
        bail!("Longitud de paquete handshake inválida: {len}");
    }
    let mut buf = vec![0u8; len];
    stream.read_exact(&mut buf).await?;
    Ok(buf)
}
