use anyhow::{anyhow, bail, Context, Result};
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use blake2::{Blake2b512, Digest};
use rand::RngCore;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};

pub const INVITE_PREFIX: &str = "mykos-mesh1";
pub const NOISE_PATTERN: &str = "Noise_XXpsk3_25519_ChaChaPoly_BLAKE2s";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MeshIdentity {
    pub node_name: String,
    pub private_key: String,
    pub public_key: String,
    pub psk: String,
}

impl MeshIdentity {
    pub fn default_path() -> Result<PathBuf> {
        if let Ok(custom) = std::env::var("MYKOS_MESH_IDENTITY") {
            let trimmed = custom.trim();
            if !trimmed.is_empty() {
                return Ok(PathBuf::from(trimmed));
            }
        }
        let home = std::env::var("HOME")
            .or_else(|_| std::env::var("USERPROFILE"))
            .map_err(|_| anyhow!("No se pudo determinar el directorio HOME"))?;
        Ok(PathBuf::from(home)
            .join(".mykos")
            .join("mesh")
            .join("identity.json"))
    }

    pub fn generate(node_name: String, join_code: Option<&str>) -> Result<Self> {
        let builder = snow::Builder::new(NOISE_PATTERN.parse()?);
        let keypair = builder
            .generate_keypair()
            .context("Error generando par de claves Noise X25519")?;

        let psk_bytes = match join_code {
            Some(code) => decode_invite_code(code)?,
            None => {
                let mut buf = [0u8; 32];
                rand::thread_rng().fill_bytes(&mut buf);
                buf
            }
        };

        Ok(Self {
            node_name: sanitize_node_name(&node_name),
            private_key: URL_SAFE_NO_PAD.encode(&keypair.private),
            public_key: URL_SAFE_NO_PAD.encode(&keypair.public),
            psk: URL_SAFE_NO_PAD.encode(psk_bytes),
        })
    }

    pub fn save(&self, path: &Path) -> Result<()> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)
                .with_context(|| format!("No se pudo crear directorio {}", parent.display()))?;
        }
        let json = serde_json::to_string_pretty(self)?;
        fs::write(path, json)
            .with_context(|| format!("No se pudo guardar identidad en {}", path.display()))?;

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let perms = fs::Permissions::from_mode(0o600);
            fs::set_permissions(path, perms)
                .with_context(|| format!("No se pudo fijar permiso 0600 en {}", path.display()))?;
        }
        Ok(())
    }

    pub fn load(path: &Path) -> Result<Self> {
        let raw = fs::read_to_string(path).with_context(|| {
            format!(
                "No existe identidad en {}. Ejecuta primero: mykos-mesh init",
                path.display()
            )
        })?;
        let id: Self = serde_json::from_str(&raw)
            .with_context(|| format!("Identidad inválida en {}", path.display()))?;
        // Validar claves al cargar
        let _ = id.private_key_bytes()?;
        let _ = id.public_key_bytes()?;
        let _ = id.psk_bytes()?;
        Ok(id)
    }

    pub fn private_key_bytes(&self) -> Result<Vec<u8>> {
        let bytes = URL_SAFE_NO_PAD
            .decode(&self.private_key)
            .context("private_key base64 inválida")?;
        if bytes.len() != 32 {
            bail!("private_key debe tener 32 bytes");
        }
        Ok(bytes)
    }

    pub fn public_key_bytes(&self) -> Result<Vec<u8>> {
        let bytes = URL_SAFE_NO_PAD
            .decode(&self.public_key)
            .context("public_key base64 inválida")?;
        if bytes.len() != 32 {
            bail!("public_key debe tener 32 bytes");
        }
        Ok(bytes)
    }

    pub fn psk_bytes(&self) -> Result<[u8; 32]> {
        let bytes = URL_SAFE_NO_PAD
            .decode(&self.psk)
            .context("psk base64 inválida")?;
        if bytes.len() != 32 {
            bail!("psk debe tener 32 bytes");
        }
        let mut arr = [0u8; 32];
        arr.copy_from_slice(&bytes);
        Ok(arr)
    }

    pub fn invite_code(&self) -> String {
        format!("{}{}", INVITE_PREFIX, self.psk)
    }

    /// Hash público derivado del PSK para filtrar en mDNS sin exponer el secreto en la LAN.
    pub fn mesh_tag(&self) -> Result<String> {
        let psk = self.psk_bytes()?;
        let mut hasher = Blake2b512::new();
        hasher.update(b"mykos-mesh-tag-v1:");
        hasher.update(psk);
        let digest = hasher.finalize();
        Ok(hex::encode(&digest[..8]))
    }

    pub fn public_fingerprint(&self) -> Result<String> {
        let pk = self.public_key_bytes()?;
        Ok(fingerprint_bytes(&pk))
    }
}

pub fn fingerprint_bytes(pk: &[u8]) -> String {
    let mut hasher = Blake2b512::new();
    hasher.update(b"mykos-node-fp-v1:");
    hasher.update(pk);
    let digest = hasher.finalize();
    hex::encode(&digest[..8])
}

pub fn decode_invite_code(code: &str) -> Result<[u8; 32]> {
    let trimmed = code.trim();
    let payload = trimmed.strip_prefix(INVITE_PREFIX).ok_or_else(|| {
        anyhow!("Código de invitación inválido: debe empezar por '{INVITE_PREFIX}'")
    })?;
    let bytes = URL_SAFE_NO_PAD
        .decode(payload)
        .context("Código de invitación malformado (base64)")?;
    if bytes.len() != 32 {
        bail!(
            "Código de invitación inválido: longitud {} bytes (se esperaban 32)",
            bytes.len()
        );
    }
    let mut arr = [0u8; 32];
    arr.copy_from_slice(&bytes);
    Ok(arr)
}

pub fn sanitize_node_name(raw: &str) -> String {
    let clean: String = raw
        .trim()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
        .take(40)
        .collect();
    if clean.is_empty() {
        "mykos-node".to_string()
    } else {
        clean
    }
}

pub fn default_hostname() -> String {
    std::env::var("HOSTNAME")
        .ok()
        .or_else(|| fs::read_to_string("/etc/hostname").ok())
        .map(|s| sanitize_node_name(&s))
        .unwrap_or_else(|| "mykos-node".to_string())
}
