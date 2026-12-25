use anyhow::{bail, Result};
use clap::{Parser, Subcommand};
use mykos_mesh::discovery::discover_peers;
use mykos_mesh::identity::{default_hostname, MeshIdentity, NOISE_PATTERN};
use mykos_mesh::mirror::{run_mirror, MirrorConfig};
use mykos_mesh::server::{run_server, ServerConfig};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::time::Duration;
use tracing_subscriber::EnvFilter;

#[derive(Parser)]
#[command(
    name = "mykos-mesh",
    version,
    about = "Red cifrada MyKOS a MyKOS en Rust (Fase 1: Modo Espejo con Noise + mDNS)"
)]
struct Cli {
    /// Ruta alternativa al archivo identity.json (por defecto ~/.mykos/mesh/identity.json)
    #[arg(long, global = true)]
    config: Option<PathBuf>,

    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Genera identidad local X25519 y crea o se une a una malla cifrada MyKOS
    Init {
        /// Nombre legible de este nodo (ej: torre-rtx5060, portatil)
        #[arg(long)]
        name: Option<String>,
        /// Código de invitación (mykos-mesh1...) para unirse a una malla existente
        #[arg(long)]
        join: Option<String>,
        /// Sobrescribir si ya existe una identidad
        #[arg(long)]
        force: bool,
    },
    /// Arranca el Nodo Principal (servidor) exponiendo inferencia local por túnel Noise
    Server {
        /// Dirección de escucha del túnel Noise
        #[arg(long, default_value = "0.0.0.0:19420")]
        bind: SocketAddr,
        /// URL del motor local de inferencia (llama.cpp :9931, Strata :18080, Avalon :18081, Ollama :11434)
        #[arg(long, default_value = "http://127.0.0.1:9931")]
        upstream: String,
        /// Desactivar anuncio automático mDNS en la LAN
        #[arg(long)]
        no_mdns: bool,
    },
    /// Arranca el Nodo Espejo (cliente) en 127.0.0.1 reenviando inferencia al Nodo Principal
    Mirror {
        /// Dirección local loopback donde escuchará el proxy OpenAI-compatible
        #[arg(long, default_value = "127.0.0.1:19421")]
        listen: SocketAddr,
        /// Dirección IP:puerto explícita del servidor (si se omite, se descubre por mDNS)
        #[arg(long)]
        peer: Option<String>,
        /// Desactivar descubrimiento mDNS
        #[arg(long)]
        no_mdns: bool,
        /// Segundos de espera para descubrimiento mDNS
        #[arg(long, default_value_t = 4)]
        timeout: u64,
    },
    /// Escanea la red local (mDNS) buscando nodos mykos-mesh activos
    Discover {
        /// Segundos de escaneo
        #[arg(long, default_value_t = 3)]
        timeout: u64,
    },
    /// Muestra la identidad local, huella criptográfica y etiqueta de malla
    Status,
}

#[tokio::main]
async fn main() -> Result<()> {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::fmt().with_env_filter(filter).init();

    let cli = Cli::parse();
    let id_path = match cli.config {
        Some(p) => p,
        None => MeshIdentity::default_path()?,
    };

    match cli.command {
        Commands::Init { name, join, force } => {
            if id_path.exists() && !force {
                bail!(
                    "Ya existe una identidad en {}. Usa --force si quieres regenerarla.",
                    id_path.display()
                );
            }
            let node_name = name.unwrap_or_else(default_hostname);
            let id = MeshIdentity::generate(node_name, join.as_deref())?;
            id.save(&id_path)?;

            println!("✅ Identidad mykos-mesh guardada en: {}", id_path.display());
            println!("   Nodo:          {}", id.node_name);
            println!("   Cifrado:       {NOISE_PATTERN}");
            println!("   Huella clave:  {}", id.public_fingerprint()?);
            println!("   Etiqueta LAN:  {}", id.mesh_tag()?);
            if join.is_none() {
                println!("\n🔑 Código de invitación (cópialo al portátil/otro PC con --join):");
                println!("   {}", id.invite_code());
                println!("\nEjemplo en el otro equipo:");
                println!("   mykos-mesh init --name portatil --join {}", id.invite_code());
            } else {
                println!("\n🔗 Unido correctamente a la malla (mesh_tag={}).", id.mesh_tag()?);
            }
        }
        Commands::Server {
            bind,
            upstream,
            no_mdns,
        } => {
            let id = MeshIdentity::load(&id_path)?;
            run_server(
                id,
                ServerConfig {
                    bind,
                    upstream,
                    enable_mdns: !no_mdns,
                },
            )
            .await?;
        }
        Commands::Mirror {
            listen,
            peer,
            no_mdns,
            timeout,
        } => {
            let id = MeshIdentity::load(&id_path)?;
            run_mirror(
                id,
                MirrorConfig {
                    listen,
                    peer,
                    enable_mdns: !no_mdns,
                    discovery_timeout_secs: timeout,
                },
            )
            .await?;
        }
        Commands::Discover { timeout } => {
            let expected_tag = MeshIdentity::load(&id_path)
                .ok()
                .and_then(|id| id.mesh_tag().ok());
            println!("🔍 Buscando nodos mykos-mesh en la LAN ({timeout}s)...");
            let peers = tokio::task::spawn_blocking(move || {
                discover_peers(Duration::from_secs(timeout.max(1)), expected_tag.as_deref())
            })
            .await??;
            if peers.is_empty() {
                println!("No se encontraron nodos mykos-mesh activos en la LAN.");
            } else {
                for p in peers {
                    let match_badge = if p.matches_mesh { "✅ tu malla" } else { "⚠️ otra malla" };
                    println!(
                        "• {} [{}] -> {} (mesh_tag={} · {})",
                        p.node_name,
                        p.role,
                        p.socket_addr(),
                        p.mesh_tag,
                        match_badge
                    );
                }
            }
        }
        Commands::Status => {
            let id = MeshIdentity::load(&id_path)?;
            println!("🕸️  mykos-mesh — Estado de Identidad");
            println!("   Archivo:       {}", id_path.display());
            println!("   Nodo:          {}", id.node_name);
            println!("   Cifrado:       {NOISE_PATTERN}");
            println!("   Huella clave:  {}", id.public_fingerprint()?);
            println!("   Etiqueta LAN:  {}", id.mesh_tag()?);
            println!("   Invitación:    {}", id.invite_code());
        }
    }

    Ok(())
}
