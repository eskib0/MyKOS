use anyhow::{Context, Result};
use mdns_sd::{ServiceDaemon, ServiceEvent, ServiceInfo};
use std::collections::HashMap;
use std::net::IpAddr;
use std::time::{Duration, Instant};

pub const MDNS_SERVICE_TYPE: &str = "_mykos-mesh._tcp.local.";

#[derive(Debug, Clone)]
pub struct DiscoveredPeer {
    pub node_name: String,
    pub host: String,
    pub ip: IpAddr,
    pub port: u16,
    pub role: String,
    pub mesh_tag: String,
    pub matches_mesh: bool,
}

impl DiscoveredPeer {
    pub fn socket_addr(&self) -> String {
        match self.ip {
            IpAddr::V4(v4) => format!("{v4}:{}", self.port),
            IpAddr::V6(v6) => format!("[{v6}]:{}", self.port),
        }
    }
}

pub struct MdnsAnnouncer {
    daemon: ServiceDaemon,
    fullname: String,
}

impl MdnsAnnouncer {
    pub fn start(node_name: &str, port: u16, mesh_tag: &str, role: &str) -> Result<Self> {
        let daemon = ServiceDaemon::new().context("Error iniciando demonio mDNS")?;
        let host_label = format!("{}.local.", node_name);
        let instance_name = format!("{node_name}-{mesh_tag}");
        let mut props = HashMap::new();
        props.insert("node".to_string(), node_name.to_string());
        props.insert("role".to_string(), role.to_string());
        props.insert("mesh_tag".to_string(), mesh_tag.to_string());
        props.insert("proto".to_string(), "1".to_string());

        let service_info =
            ServiceInfo::new(MDNS_SERVICE_TYPE, &instance_name, &host_label, (), port, props)
                .context("Error creando registro ServiceInfo mDNS")?
                .enable_addr_auto();

        let fullname = service_info.get_fullname().to_string();
        daemon
            .register(service_info)
            .context("Error registrando servicio mDNS en la LAN")?;

        Ok(Self { daemon, fullname })
    }
}

impl Drop for MdnsAnnouncer {
    fn drop(&mut self) {
        let _ = self.daemon.unregister(&self.fullname);
        let _ = self.daemon.shutdown();
    }
}

pub fn discover_peers(
    timeout: Duration,
    expected_mesh_tag: Option<&str>,
) -> Result<Vec<DiscoveredPeer>> {
    let daemon = ServiceDaemon::new().context("Error iniciando cliente mDNS")?;
    let receiver = daemon
        .browse(MDNS_SERVICE_TYPE)
        .context("Error navegando servicios mDNS")?;

    let deadline = Instant::now() + timeout;
    let mut found: HashMap<String, DiscoveredPeer> = HashMap::new();

    while Instant::now() < deadline {
        let remaining = deadline.saturating_duration_since(Instant::now());
        let wait = remaining.min(Duration::from_millis(200));
        match receiver.recv_timeout(wait) {
            Ok(ServiceEvent::ServiceResolved(info)) => {
                let props = info.get_properties();
                let node_name = props
                    .get_property_val_str("node")
                    .unwrap_or(info.get_fullname())
                    .to_string();
                let role = props
                    .get_property_val_str("role")
                    .unwrap_or("server")
                    .to_string();
                let mesh_tag = props
                    .get_property_val_str("mesh_tag")
                    .unwrap_or("")
                    .to_string();
                let matches_mesh = expected_mesh_tag
                    .map(|expected| expected == mesh_tag)
                    .unwrap_or(true);

                // Preferir IPv4 no-link-local cuando esté disponible
                let chosen_ip = info
                    .get_addresses()
                    .iter()
                    .copied()
                    .find(|ip| matches!(ip, IpAddr::V4(v4) if !v4.is_loopback()))
                    .or_else(|| {
                        info.get_addresses()
                            .iter()
                            .copied()
                            .find(|ip| ip.is_ipv4())
                    })
                    .or_else(|| info.get_addresses().iter().copied().next());

                if let Some(ip) = chosen_ip {
                    let key = format!("{}:{}:{}", node_name, ip, info.get_port());
                    found.insert(
                        key,
                        DiscoveredPeer {
                            node_name,
                            host: info.get_hostname().to_string(),
                            ip,
                            port: info.get_port(),
                            role,
                            mesh_tag,
                            matches_mesh,
                        },
                    );
                }
            }
            Ok(_) => {}
            Err(_) => {}
        }
    }

    let _ = daemon.stop_browse(MDNS_SERVICE_TYPE);
    let _ = daemon.shutdown();

    let mut peers: Vec<DiscoveredPeer> = found.into_values().collect();
    peers.sort_by(|a, b| b.matches_mesh.cmp(&a.matches_mesh).then(a.node_name.cmp(&b.node_name)));
    Ok(peers)
}
