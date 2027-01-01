//! `config.toml` in the data directory.

use crate::config_check::{self, CheckOptions};
use serde::{Deserialize, Serialize};
use std::net::SocketAddr;
use std::path::Path;

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct Config {
    /// Listen address. Non-loopback requires `exposure = "lan"` or `"internet"` (NET-003).
    pub bind: String,
    /// Optional route-group listeners. If any is set, only the explicitly listed groups listen.
    pub listener_groups: ListenerGroups,
    pub exposure: Exposure,
    /// Require coordinator-CA-issued client certificates on the worker channel. Browser/API
    /// listeners remain authenticated by their own session or bearer credentials.
    pub worker_mtls: bool,
    /// True only when a trusted reverse proxy serves the public certificate and forwards HTTPS
    /// traffic to this coordinator. The coordinator listener itself remains TLS-only.
    pub tls_terminator: bool,
    /// Optional security-event webhook. It is required by Internet exposure and must be HTTPS.
    pub security_webhook_url: Option<String>,
    /// Minimum TLS version. TLS 1.2 is an explicit compatibility opt-in.
    pub min_tls: String,
    pub max_events_per_worker: u64,
    /// Extra exact Origin values accepted for cookie-authenticated writes
    /// (the default is `https://<Host header>`).
    pub allowed_origins: Vec<String>,
    /// Proxy CIDRs allowed to supply the real client address in Forwarded/X-Forwarded-For.
    pub trusted_proxies: Vec<String>,
    /// Directory with the built web interface (`index.html`, `app.js`, ...). Unset: `web` next to
    /// the executable, else `/usr/share/bridge-coordinator/web`.
    pub web_dir: Option<String>,
    /// Optional operator-managed TLS certificate and key. When both are set, the
    /// server watches these files and uses a valid replacement on new handshakes.
    pub tls_cert_file: Option<String>,
    pub tls_key_file: Option<String>,
    /// Exact SNI hostname for the operator-managed identity; all other names use the internal CA.
    pub tls_cert_name: Option<String>,
    /// Canonical HTTPS DNS origin for passkeys. Once passkeys exist, the first registered origin
    /// is persisted in the coordinator database and cannot be changed without re-enrolment.
    pub public_origin: Option<String>,
    /// Total concurrent TCP connections; further connections are closed immediately (NET-010).
    pub max_connections: usize,
    /// Concurrent TCP connections from one client address (IPv6 clients counted by /64).
    pub max_connections_per_ip: usize,
    /// Slots out of `max_connections` that only worker connections with a valid worker token can
    /// use once the other slots are taken (capped at a quarter of `max_connections`).
    pub worker_reserve_connections: usize,
    /// Seconds to receive a complete request body once the handler starts reading it (slow-body limit).
    pub request_body_timeout_secs: u64,
    /// Seconds an HTTP connection may wait for the next request header (keep-alive idle and
    /// slow-header limit).
    pub http_idle_timeout_secs: u64,
    /// Seconds between server pings on browser `/stream` and terminal WebSockets.
    pub ws_ping_interval_secs: u64,
    /// Close a browser WebSocket that has sent nothing (not even a pong) for this many seconds.
    pub ws_idle_timeout_secs: u64,
    /// Authenticated mutation budget per token in a rolling 60-second window.
    pub mutation_limit_per_token: usize,
    /// Authenticated mutation budget per client address in a rolling 60-second window.
    pub mutation_limit_per_address: usize,
    /// Coordinator-wide authenticated mutation budget in a rolling 60-second window. Absent under
    /// Internet exposure, it is 300, so that an existing configuration still starts.
    pub mutation_limit_global: usize,
    /// Maximum lifetime for a newly-created API token, in days (0/no expiry remains LAN-only).
    pub max_token_lifetime_days: u32,
    /// Hours between automatic database backups (PRD-013). 0 turns automatic backups off.
    pub backup_interval_hours: u64,
    /// Number of automatic backups kept; older ones are deleted after a new one succeeds.
    pub backup_keep: u32,
    /// Directory for automatic backups. Unset: `backups` in the data directory.
    pub backup_dir: Option<String>,
    /// Test hook: when above 0, the interval in seconds, replacing `backup_interval_hours`.
    pub backup_interval_seconds: u64,
    /// Opt-in daily check of GitHub releases for a newer coordinator (PRD-011). Off by default.
    pub update_check: bool,
}

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Exposure {
    #[default]
    Loopback,
    Lan,
    Internet,
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields, default)]
pub struct ListenerGroups {
    pub console_rest: Option<String>,
    pub worker_channel: Option<String>,
    pub health: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ListenerGroup {
    Combined,
    ConsoleRest,
    WorkerChannel,
    Health,
}

impl Default for Config {
    fn default() -> Self {
        Config {
            bind: "127.0.0.1:8443".into(),
            listener_groups: ListenerGroups::default(),
            exposure: Exposure::Loopback,
            worker_mtls: false,
            tls_terminator: false,
            security_webhook_url: None,
            min_tls: "1.3".into(),
            max_events_per_worker: 50_000,
            allowed_origins: vec![],
            trusted_proxies: vec![],
            web_dir: None,
            tls_cert_file: None,
            tls_key_file: None,
            tls_cert_name: None,
            public_origin: None,
            max_connections: 256,
            max_connections_per_ip: 32,
            worker_reserve_connections: 16,
            request_body_timeout_secs: 30,
            http_idle_timeout_secs: 30,
            ws_ping_interval_secs: 30,
            ws_idle_timeout_secs: 90,
            mutation_limit_per_token: 30,
            mutation_limit_per_address: 120,
            mutation_limit_global: crate::auth::DEFAULT_GLOBAL_MUTATION_LIMIT_PER_MINUTE,
            max_token_lifetime_days: 3650,
            backup_interval_hours: 24,
            backup_keep: 7,
            backup_dir: None,
            backup_interval_seconds: 0,
            update_check: false,
        }
    }
}

/// Data directory used when neither `--data-dir` nor `BRIDGE_COORDINATOR_DATA_DIR` is given
/// (the systemd unit's `StateDirectory`).
pub const DEFAULT_DATA_DIR: &str = "/var/lib/bridge-coordinator";
pub const ENV_DATA_DIR: &str = "BRIDGE_COORDINATOR_DATA_DIR";
pub const ENV_BIND: &str = "BRIDGE_COORDINATOR_BIND";
pub const ENV_EXPOSURE: &str = "BRIDGE_COORDINATOR_EXPOSURE";
/// Deprecated compatibility setting. Prefer [`ENV_EXPOSURE`].
pub const ENV_LAN_ENABLED: &str = "BRIDGE_COORDINATOR_LAN_ENABLED";
/// Comma-separated host names and addresses browsers and workers use to reach the coordinator.
/// When set, they replace discovery for the certificate (`init`, `cert renew`) and for the URLs
/// `info` prints. Needed in a container, where the discovered names are container-internal.
pub const ENV_PUBLIC_NAMES: &str = "BRIDGE_COORDINATOR_PUBLIC_NAMES";
/// Port in the printed URLs when it differs from the bind port (a published container port).
pub const ENV_PUBLIC_PORT: &str = "BRIDGE_COORDINATOR_PUBLIC_PORT";
/// Set by the container image: network exposure is decided by the published port, not `lan_enabled`.
pub const ENV_CONTAINER: &str = "BRIDGE_COORDINATOR_CONTAINER";

/// `config.toml` text written by `init`, generated from [`Config::default`] so the file and the
/// built-in defaults cannot differ. A non-loopback `bind` also selects LAN exposure.
pub fn config_text(bind: &str, lan_enabled: bool) -> String {
    config_text_for_exposure(bind, if lan_enabled { Exposure::Lan } else { Exposure::Loopback })
}

pub fn config_text_for_exposure(bind: &str, exposure: Exposure) -> String {
    let d = Config::default();
    let exposure = match exposure {
        Exposure::Loopback => "loopback",
        Exposure::Lan => "lan",
        Exposure::Internet => "internet",
    };
    format!(
        "# bridge-coordinator configuration. Every key has a built-in default; environment\n\
    # variables BRIDGE_COORDINATOR_BIND and BRIDGE_COORDINATOR_EXPOSURE override bind/exposure.\n\
    # Exposure: loopback (default), lan, or internet.\n\
    bind = \"{bind}\"\n\
    exposure = \"{exposure}\"\n\
    # Optional mutual TLS for worker connections; certificates are issued at worker enrollment.\n\
    worker_mtls = false\n\
    tls_terminator = false\n\
    # Optional HTTPS webhook for security notifications; required for internet exposure.\n\
    # security_webhook_url = \"https://admin.example.test/bridge-events\"\n\
    # Optional split listeners. If any value is set, only listed groups are exposed;\n\
    # unlisted groups are disabled. With all three omitted, `bind` serves every group.\n\
    # [listener_groups]\n\
    # console_rest = \"127.0.0.1:8443\"\n\
    # worker_channel = \"127.0.0.1:8444\"\n\
    # health = \"127.0.0.1:8445\"\n\
    # Minimum TLS version. Keep 1.3 unless an older client requires TLS 1.2.\n\
    min_tls = \"{}\"\n\
    # Stored events per worker; oldest are deleted first.\n\
    max_events_per_worker = {}\n\
    # Extra exact Origin values accepted for cookie-authenticated writes.\n\
    allowed_origins = []\n\
    trusted_proxies = []\n\
    # Canonical HTTPS DNS origin for passkeys; omit to bind it at first registration.\n\
    # public_origin = \"https://bridge.example.test\"\n\
    # Directory with the built web interface; default: web next to the executable, then\n\
    # /usr/share/bridge-coordinator/web.\n\
    # web_dir = \"/path/to/web\"\n\
    # Total concurrent TCP connections; excess connections are closed immediately.\n\
    max_connections = {}\n\
    # Concurrent connections from one client address (IPv6 clients by /64).\n\
    max_connections_per_ip = {}\n\
    # Connection slots kept for workers with a valid token when the others are full.\n\
    worker_reserve_connections = {}\n\
    # Seconds to receive a complete request body (slow-body limit).\n\
    request_body_timeout_secs = {}\n\
    # Seconds to wait for the next request header on an idle HTTP connection.\n\
    http_idle_timeout_secs = {}\n\
    # Browser WebSockets (/stream, /terminal): server ping interval and inactivity close.\n\
    ws_ping_interval_secs = {}\n\
    ws_idle_timeout_secs = {}\n\
    # Authenticated mutation budget per token and client address per rolling 60 seconds.\n\
    mutation_limit_per_token = {}\n\
    mutation_limit_per_address = {}\n\
    # Coordinator-wide budget for all signed-in writes together (internet exposure: at most 300).\n\
    mutation_limit_global = {}\n\
    # Maximum lifetime for newly created API tokens, in days (up to ten years).\n\
    max_token_lifetime_days = {}\n\
    # Automatic database backups: hours between backups (0 = off), how many to keep, and the\n\
    # directory (default: backups in the data directory, mode 0700). See install.md.\n\
    backup_interval_hours = {}\n\
    backup_keep = {}\n\
    # backup_dir = \"/var/backups/bridge-coordinator\"\n\
    # Opt-in: once a day ask the public GitHub releases API whether a newer release exists. Sends only a\n\
    # generic User-Agent (bridge-coordinator); no cookies, no install id. See coordinator.md.\n\
    update_check = false\n",
        d.min_tls,
        d.max_events_per_worker,
        d.max_connections,
        d.max_connections_per_ip,
        d.worker_reserve_connections,
        d.request_body_timeout_secs,
        d.http_idle_timeout_secs,
        d.ws_ping_interval_secs,
        d.ws_idle_timeout_secs,
        d.mutation_limit_per_token,
        d.mutation_limit_per_address,
        if exposure == "internet" {
            crate::auth::INTERNET_GLOBAL_MUTATION_LIMIT_PER_MINUTE
        } else {
            d.mutation_limit_global
        },
        d.max_token_lifetime_days,
        d.backup_interval_hours,
        d.backup_keep
    )
}

/// Persist the first completed passkey registration's canonical origin in `config.toml` when the
/// operator did not preconfigure one. The database is still authoritative during the live
/// process; this keeps the effective RP ID visible and stable across upgrades and restores.
pub fn persist_public_origin(dir: &Path, origin: &str) -> Result<(), String> {
    let canonical = crate::passkeys::canonical_origin(origin)?;
    if canonical != origin {
        return Err("passkey origin is not canonical".into());
    }
    let path = dir.join("config.toml");
    let text = std::fs::read_to_string(&path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    let value: toml::Value = toml::from_str(&text).map_err(|e| format!("invalid {}: {e}", path.display()))?;
    if let Some(existing) = value.get("public_origin").and_then(toml::Value::as_str) {
        return if existing == origin {
            Ok(())
        } else {
            Err("configured public_origin does not match the registered passkey origin".into())
        };
    }
    let mut updated = text;
    if !updated.ends_with('\n') {
        updated.push('\n');
    }
    updated.push_str(&format!(
        "\n# Fixed by the first passkey registration. Re-enrol passkeys before changing this RP ID.\npublic_origin = \"{origin}\"\n"
    ));
    crate::write_replace(&path, updated.as_bytes(), 0o600).map_err(|e| format!("cannot persist public_origin: {e}"))
}

/// Parse a boolean environment value (`1/0`, `true/false`, `yes/no`, `on/off`).
pub fn parse_bool(name: &str, v: &str) -> Result<bool, String> {
    match v.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Ok(true),
        "0" | "false" | "no" | "off" => Ok(false),
        _ => Err(format!("{name} must be true or false, not {v:?}")),
    }
}

pub fn parse_exposure(name: &str, v: &str) -> Result<Exposure, String> {
    match v.trim().to_ascii_lowercase().as_str() {
        "loopback" => Ok(Exposure::Loopback),
        "lan" => Ok(Exposure::Lan),
        "internet" => Ok(Exposure::Internet),
        _ => Err(format!("{name} must be loopback, lan or internet, not {v:?}")),
    }
}

/// Replace the legacy root key `lan_enabled` by `exposure` in the file text, keeping comments and
/// ordering. Returns `None` when the file has no usable legacy key (absent, unparsable or not a
/// boolean; the validator reports those). An explicit `exposure` wins over the legacy key.
fn migrate_legacy_lan_enabled(text: &str) -> Option<String> {
    let table: toml::Table = text.parse().ok()?;
    let legacy_lan = table.get("lan_enabled")?.as_bool()?;
    let selected = match table.get("exposure").and_then(toml::Value::as_str) {
        Some(explicit) => explicit.to_string(),
        None => if legacy_lan { "lan" } else { "loopback" }.to_string(),
    };
    let has_exposure = table.contains_key("exposure");
    let mut migrated = String::new();
    let mut inserted = has_exposure;
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.starts_with("lan_enabled") && trimmed.split_once('=').is_some_and(|(key, _)| key.trim() == "lan_enabled") {
            continue;
        }
        migrated.push_str(line);
        migrated.push('\n');
        if !inserted && trimmed.starts_with("bind") && trimmed.split_once('=').is_some_and(|(key, _)| key.trim() == "bind") {
            migrated.push_str(&format!("exposure = \"{selected}\"\n"));
            inserted = true;
        }
    }
    if !inserted {
        migrated.push_str(&format!("exposure = \"{selected}\"\n"));
    }
    Some(migrated)
}

impl Config {
    /// Read and validate `config.toml` with the environment overrides. All problems are reported
    /// together, one `config error: ...` line each (see `config_check.rs`).
    pub fn load(dir: &Path) -> Result<Config, String> {
        Self::load_with(dir, CheckOptions::default())
    }

    /// [`Config::load`] plus the checks that only matter before serving: a non-loopback bind needs
    /// `exposure = "lan"` or `"internet"`, and `web_dir` must hold an `index.html` unless `--web-dir` replaces it.
    pub fn load_checked(dir: &Path, web_dir_overridden: bool) -> Result<Config, String> {
        Self::load_with(
            dir,
            CheckOptions {
                require_lan: true,
                check_paths: !web_dir_overridden,
            },
        )
    }

    fn load_with(dir: &Path, opts: CheckOptions) -> Result<Config, String> {
        let path = dir.join("config.toml");
        let mut text = std::fs::read_to_string(&path).map_err(|e| format!("cannot read {}: {e} (run `init` first)", path.display()))?;
        if let Some(migrated) = migrate_legacy_lan_enabled(&text) {
            crate::write_replace(&path, migrated.as_bytes(), 0o600).map_err(|e| format!("cannot migrate {}: {e}", path.display()))?;
            text = migrated;
        }
        config_check::evaluate_env(&text, opts).map_err(|errors| errors.join("\n"))
    }

    /// Seconds between automatic backups, `None` when they are off.
    pub fn backup_interval(&self) -> Option<u64> {
        let secs = if self.backup_interval_seconds > 0 {
            self.backup_interval_seconds
        } else {
            self.backup_interval_hours.saturating_mul(3600)
        };
        (secs > 0).then_some(secs)
    }

    /// Directory of the automatic backups.
    pub fn backup_directory(&self, data_dir: &Path) -> std::path::PathBuf {
        match &self.backup_dir {
            Some(d) => std::path::PathBuf::from(d),
            None => data_dir.join("backups"),
        }
    }

    pub(crate) fn validate_internet_static(&self) -> Result<(), String> {
        if self.exposure != Exposure::Internet {
            return Ok(());
        }
        let mut missing = Vec::new();
        if self.min_tls != "1.3" {
            missing.push("TLS 1.3 minimum (min_tls = \"1.3\")");
        }
        if self.max_token_lifetime_days > 90 {
            missing.push("maximum API token lifetime of 90 days (max_token_lifetime_days <= 90)");
        }
        if self.tls_cert_file.is_none() && !self.tls_terminator {
            missing.push("a public TLS certificate or trusted TLS terminator (tls_cert_file or tls_terminator = true)");
        }
        if self.mutation_limit_per_token > 10
            || self.mutation_limit_per_address > 60
            || self.mutation_limit_global > crate::auth::INTERNET_GLOBAL_MUTATION_LIMIT_PER_MINUTE
            || self.max_connections > 128
        {
            missing.push("stricter Internet rate and connection limits (per-token <= 10, per-address <= 60, global <= 300, max_connections <= 128)");
        }
        if self.security_webhook_url.is_none() {
            missing.push("security notifications (security_webhook_url)");
        }
        if !missing.is_empty() {
            return Err(format!("internet exposure refused: missing {}", missing.join("; ")));
        }
        Ok(())
    }

    pub fn bind_addr(&self) -> Result<SocketAddr, String> {
        self.bind.parse().map_err(|e| format!("invalid bind address {:?}: {e}", self.bind))
    }

    /// Parse the bind address and refuse non-loopback exposure in loopback mode.
    pub fn checked_bind(&self) -> Result<SocketAddr, String> {
        let addr = self.bind_addr()?;
        if !addr.ip().is_loopback() && self.exposure == Exposure::Loopback {
            return Err(format!("refusing to bind {addr}: set exposure = \"lan\" or \"internet\" in config.toml"));
        }
        Ok(addr)
    }

    pub fn listener_binds(&self) -> Result<Vec<(ListenerGroup, SocketAddr)>, String> {
        let groups = [
            (ListenerGroup::ConsoleRest, self.listener_groups.console_rest.as_deref()),
            (ListenerGroup::WorkerChannel, self.listener_groups.worker_channel.as_deref()),
            (ListenerGroup::Health, self.listener_groups.health.as_deref()),
        ];
        if groups.iter().all(|(_, address)| address.is_none()) {
            return Ok(vec![(ListenerGroup::Combined, self.checked_bind()?)]);
        }
        let mut binds = Vec::new();
        for (group, address) in groups {
            if let Some(address) = address {
                let addr = address
                    .parse::<SocketAddr>()
                    .map_err(|e| format!("invalid listener address {address:?}: {e}"))?;
                if !addr.ip().is_loopback() && self.exposure == Exposure::Loopback {
                    return Err(format!("refusing to bind {addr}: set exposure = \"lan\" or \"internet\" in config.toml"));
                }
                binds.push((group, addr));
            }
        }
        Ok(binds)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    static TEMP_CONFIG_COUNTER: AtomicU64 = AtomicU64::new(0);

    fn temp_config(text: &str) -> std::path::PathBuf {
        let dir = loop {
            let nonce = TEMP_CONFIG_COUNTER.fetch_add(1, Ordering::Relaxed);
            let candidate = std::env::temp_dir().join(format!("bridge-config-test-{}-{nonce}", std::process::id()));
            match std::fs::create_dir(&candidate) {
                Ok(()) => break candidate,
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(error) => panic!("cannot create test config directory {}: {error}", candidate.display()),
            }
        };
        std::fs::write(dir.join("config.toml"), text).unwrap();
        dir
    }

    #[test]
    fn parallel_test_config_directories_are_unique_and_do_not_overwrite() {
        let threads: Vec<_> = (0..32)
            .map(|index| std::thread::spawn(move || (index, temp_config(&format!("# config {index}\n")))))
            .collect();
        let configs: Vec<_> = threads.into_iter().map(|thread| thread.join().unwrap()).collect();
        let unique: std::collections::HashSet<_> = configs.iter().map(|(_, path)| path).collect();
        assert_eq!(unique.len(), configs.len());
        for (index, path) in configs {
            assert_eq!(std::fs::read_to_string(path.join("config.toml")).unwrap(), format!("# config {index}\n"));
            std::fs::remove_dir_all(path).unwrap();
        }
    }

    #[test]
    fn an_internet_configuration_without_a_global_limit_still_loads() {
        // An upgrade adds the setting: a working Internet configuration must not need an edit.
        let text = config_text_for_exposure("0.0.0.0:8443", Exposure::Internet)
            .replace("mutation_limit_global = 300\n", "")
            .replace("mutation_limit_per_token = 30", "mutation_limit_per_token = 10")
            .replace("mutation_limit_per_address = 120", "mutation_limit_per_address = 60")
            .replace("max_connections = 256", "max_connections = 128")
            .replace("max_token_lifetime_days = 3650", "max_token_lifetime_days = 90")
            .replace("tls_terminator = false", "tls_terminator = true")
            .replace("# security_webhook_url", "security_webhook_url");
        let text = text + "public_origin = \"https://bridge.example.test\"\n";
        let cfg = crate::config_check::evaluate(
            &text,
            &|_| None,
            crate::config_check::CheckOptions {
                check_paths: false,
                require_lan: false,
            },
        )
        .unwrap();
        assert_eq!(cfg.mutation_limit_global, 300);
    }

    #[test]
    fn mutation_limits_default_and_are_bounded() {
        let defaults = Config::default();
        assert_eq!((defaults.mutation_limit_per_token, defaults.mutation_limit_per_address), (30, 120));

        let valid = temp_config(&config_text("127.0.0.1:8443", false));
        assert_eq!(Config::load(&valid).unwrap().mutation_limit_per_token, 30);
        let _ = std::fs::remove_dir_all(valid);

        let invalid = temp_config(&config_text("127.0.0.1:8443", false).replace("mutation_limit_per_address = 120", "mutation_limit_per_address = 0"));
        assert!(Config::load(&invalid).unwrap_err().contains("mutation limits"));
        let _ = std::fs::remove_dir_all(invalid);
    }

    #[test]
    fn trusted_proxy_configuration_is_bounded_and_requires_cidrs() {
        let valid = temp_config(&config_text("127.0.0.1:8443", false).replace("trusted_proxies = []", "trusted_proxies = [\"10.0.0.0/8\", \"2001:db8::/32\"]"));
        assert_eq!(Config::load(&valid).unwrap().trusted_proxies.len(), 2);
        std::fs::remove_dir_all(valid).unwrap();

        let invalid = temp_config(&config_text("127.0.0.1:8443", false).replace("trusted_proxies = []", "trusted_proxies = [\"10.0.0.1\"]"));
        assert!(Config::load(&invalid).unwrap_err().contains("valid IPv4 or IPv6 CIDRs"));
        std::fs::remove_dir_all(invalid).unwrap();
    }

    #[test]
    fn listener_groups_default_to_combined_and_enable_only_explicit_groups_when_split() {
        let defaults = Config::default().listener_binds().unwrap();
        assert_eq!(defaults, vec![(ListenerGroup::Combined, "127.0.0.1:8443".parse().unwrap())]);

        let dir = temp_config(&format!(
            "{}\n[listener_groups]\nworker_channel = \"127.0.0.1:9444\"\nhealth = \"127.0.0.1:9445\"\n",
            config_text("127.0.0.1:8443", false)
        ));
        let config = Config::load(&dir).unwrap();
        assert_eq!(
            config.listener_binds().unwrap(),
            vec![
                (ListenerGroup::WorkerChannel, "127.0.0.1:9444".parse().unwrap()),
                (ListenerGroup::Health, "127.0.0.1:9445".parse().unwrap()),
            ]
        );
        std::fs::remove_dir_all(dir).unwrap();

        let lan_only = temp_config(&format!(
            "{}\n[listener_groups]\nconsole_rest = \"0.0.0.0:8443\"\n",
            config_text("127.0.0.1:8443", false)
        ));
        assert!(Config::load_checked(&lan_only, true).unwrap_err().contains("exposure"));
        std::fs::remove_dir_all(lan_only).unwrap();
    }

    #[test]
    fn api_token_lifetime_default_is_ten_years_and_config_is_bounded() {
        assert_eq!(Config::default().max_token_lifetime_days, 3650);
        let valid = temp_config(&config_text("127.0.0.1:8443", false).replace("max_token_lifetime_days = 3650", "max_token_lifetime_days = 30"));
        assert_eq!(Config::load(&valid).unwrap().max_token_lifetime_days, 30);
        std::fs::remove_dir_all(valid).unwrap();

        let invalid = temp_config(&config_text("127.0.0.1:8443", false).replace("max_token_lifetime_days = 3650", "max_token_lifetime_days = 0"));
        assert!(Config::load(&invalid).unwrap_err().contains("max_token_lifetime_days"));
        std::fs::remove_dir_all(invalid).unwrap();
    }

    #[test]
    fn legacy_lan_enabled_migrates_to_exposure_and_preserves_comments() {
        let old = config_text("0.0.0.0:8443", false).replace("exposure = \"loopback\"", "lan_enabled = true");
        let dir = temp_config(&old);
        let loaded = Config::load(&dir).unwrap();
        assert_eq!(loaded.exposure, Exposure::Lan);
        assert!(loaded.checked_bind().is_ok());
        let migrated = std::fs::read_to_string(dir.join("config.toml")).unwrap();
        assert!(migrated.contains("# Exposure: loopback (default), lan, or internet."));
        assert!(migrated.contains("exposure = \"lan\""));
        assert!(!migrated.contains("lan_enabled"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn internet_exposure_names_each_missing_static_precondition() {
        let ready = Config {
            exposure: Exposure::Internet,
            max_token_lifetime_days: 90,
            tls_terminator: true,
            mutation_limit_per_token: 10,
            mutation_limit_per_address: 60,
            mutation_limit_global: 300,
            max_connections: 128,
            security_webhook_url: Some("https://notify.example.test/events".into()),
            ..Config::default()
        };
        assert!(ready.validate_internet_static().is_ok());

        let mut bad = ready.clone();
        bad.min_tls = "1.2".into();
        assert!(bad.validate_internet_static().unwrap_err().contains("TLS 1.3 minimum"));

        let mut bad = ready.clone();
        bad.max_token_lifetime_days = 91;
        assert!(bad.validate_internet_static().unwrap_err().contains("maximum API token lifetime of 90 days"));

        let mut bad = ready.clone();
        bad.tls_terminator = false;
        assert!(bad
            .validate_internet_static()
            .unwrap_err()
            .contains("public TLS certificate or trusted TLS terminator"));

        let mut bad = ready.clone();
        bad.mutation_limit_per_token = 11;
        assert!(bad
            .validate_internet_static()
            .unwrap_err()
            .contains("stricter Internet rate and connection limits"));

        let mut bad = ready.clone();
        bad.mutation_limit_global = 301;
        assert!(bad.validate_internet_static().unwrap_err().contains("global <= 300"));

        let mut bad = ready;
        bad.security_webhook_url = None;
        assert!(bad.validate_internet_static().unwrap_err().contains("security notifications"));
    }

    #[test]
    fn webhook_configuration_requires_https_without_embedded_credentials() {
        for value in ["http://notify.example.test/events", "https://user:pass@notify.example.test/events"] {
            let text = format!("{}\nsecurity_webhook_url = {value:?}\n", config_text("127.0.0.1:8443", false));
            let dir = temp_config(&text);
            assert!(Config::load(&dir).unwrap_err().contains("HTTPS URL"));
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[test]
    fn first_passkey_origin_is_persisted_and_ip_origins_are_refused() {
        let dir = temp_config(&config_text("127.0.0.1:8443", false));
        persist_public_origin(&dir, "https://bridge.example.test").unwrap();
        let config = Config::load(&dir).unwrap();
        assert_eq!(config.public_origin.as_deref(), Some("https://bridge.example.test"));
        assert!(persist_public_origin(&dir, "https://other.example.test").is_err());
        std::fs::remove_dir_all(&dir).unwrap();

        let dir = temp_config(&format!(
            "{}\npublic_origin = \"https://192.0.2.1:8443\"\n",
            config_text("127.0.0.1:8443", false)
        ));
        assert!(Config::load(&dir).unwrap_err().contains("HTTPS DNS origin"));
        std::fs::remove_dir_all(dir).unwrap();
    }
}
