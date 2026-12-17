use std::{
    env,
    path::{Path, PathBuf},
    process::{ExitStatus, Stdio},
    sync::Arc,
};

use async_trait::async_trait;
use serde_json::Value;
use sha2::{Digest, Sha256};
use tokio::{
    io::{AsyncBufReadExt, AsyncRead, BufReader},
    process::Command,
    sync::{Mutex, mpsc::UnboundedSender},
};

use crate::services::firmware::sanitize_component;
use crate::services::project::{ProjectKind, compose_managed_project, inspect_project};

#[derive(Debug, Clone)]
pub struct BuildRequest {
    pub build_id: String,
    pub project_name: String,
    pub project_dir: PathBuf,
    pub target: String,
    pub version: String,
}

#[derive(Debug)]
pub struct BuildArtifact {
    pub path: PathBuf,
    pub filename: String,
    pub exit_code: Option<i32>,
}

#[derive(Debug, thiserror::Error)]
#[error("{message}")]
pub struct BuildFailure {
    pub message: String,
    pub details: Option<String>,
    pub exit_code: Option<i32>,
}

impl BuildFailure {
    fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
            details: None,
            exit_code: None,
        }
    }

    fn command_failed(name: &str, status: ExitStatus) -> Self {
        let exit_code = status.code();
        Self {
            message: format!("{name} failed"),
            details: Some(format!(
                "Process exited with code {}",
                exit_code.map_or_else(|| "unknown".to_owned(), |code| code.to_string())
            )),
            exit_code,
        }
    }
}

#[async_trait]
pub trait FirmwareBuilder: Send + Sync {
    async fn build(
        &self,
        request: BuildRequest,
        logs: UnboundedSender<String>,
    ) -> Result<BuildArtifact, BuildFailure>;
}

#[derive(Clone)]
pub struct LocalFirmwareBuilder {
    build_dir: PathBuf,
    runtime_template_dir: PathBuf,
    cargo_target_dir: PathBuf,
    esp_idf_tools_dir: Option<PathBuf>,
    python_path: Option<PathBuf>,
    public_base_url: String,
    rust_toolchain: Option<String>,
    managed_environment: ManagedFirmwareEnvironment,
    build_lock: Arc<Mutex<()>>,
}

#[derive(Clone, Default)]
struct ManagedFirmwareEnvironment {
    wifi_ssid: Option<String>,
    wifi_password: Option<String>,
    device_name: Option<String>,
}

impl ManagedFirmwareEnvironment {
    fn load() -> Self {
        Self {
            wifi_ssid: env::var("WIFI_SSID").ok(),
            wifi_password: env::var("WIFI_PASS").ok(),
            device_name: nonempty_env("DEVICE_NAME"),
        }
    }

    fn apply(&self, command: &mut Command, public_url: &str) -> Result<Option<super::ota_safety::BuildIdentity>, BuildFailure> {
        self.apply_wifi_bootstrap(command);
        if let Some(name) = self.device_name.as_deref() {
            command.env("DEVICE_NAME", name);
        }
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
        let file = root.join(".env");
        let settings = match dotenvy::from_path_iter(file) {
            Ok(entries) => entries.collect::<Result<std::collections::HashMap<_, _>, _>>()
                .map_err(|_| BuildFailure::new("Could not read firmware credentials from .env"))?,
            Err(dotenvy::Error::Io(error)) if error.kind() == std::io::ErrorKind::NotFound => Default::default(),
            Err(_) => return Err(BuildFailure::new("Could not read firmware credentials from .env")),
        };
        let device = settings.get("DEVICE_ID").map_or("", String::as_str);
        let token = settings.get("DEVICE_OTA_TOKEN").map_or("", String::as_str);
        let gateway = env::var("GATEWAY_PUBLIC_URL").ok()
            .or_else(|| settings.get("GATEWAY_PUBLIC_URL").cloned());
        let protected = gateway.as_deref().is_some_and(|url| url.trim_end_matches('/') == public_url.trim_end_matches('/'))
            || public_url.strip_prefix("https://").is_some_and(|host| host.trim_end_matches('/').ends_with(".ts.net"));
        if protected {
            let auth_file = env::var("GATEWAY_AUTH_FILE").ok()
                .or_else(|| settings.get("GATEWAY_AUTH_FILE").cloned())
                .filter(|path| !path.is_empty()).unwrap_or_else(|| "data/private/dashboard-auth.json".into());
            let auth = std::fs::read(root.join(auth_file)).ok()
                .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
                .ok_or_else(|| BuildFailure::new("Cannot read the gateway device registry for the firmware build"))?;
            validate_ota_credential(device, token, Some(&auth))?;
        } else {
            validate_ota_credential(device, token, None)?;
        }
        command.env("DEVICE_OTA_TOKEN", token);
        if device.is_empty() {
            command.env_remove("DEVICE_ID");
        } else {
            command.env("DEVICE_ID", device);
        }
        apply_device_certificates(command)?;
        Ok(protected.then(|| super::ota_safety::BuildIdentity::new(device, token, public_url)))
    }

    fn apply_wifi_bootstrap(&self, command: &mut Command) {
        // Saved board settings win. Empty values mean first-boot AP provisioning.
        // Preserve spaces in actual SSIDs/passwords and clear stale inherited values.
        command.env("WIFI_SSID", self.wifi_ssid.as_deref().unwrap_or(""));
        command.env("WIFI_PASS", self.wifi_password.as_deref().unwrap_or(""));
    }
}

fn validate_ota_credential(device: &str, token: &str, gateway: Option<&Value>) -> Result<(), BuildFailure> {
    if gateway.is_some() && (device.is_empty() || token.is_empty()) {
        return Err(BuildFailure::new("Protected OTA builds require DEVICE_ID and DEVICE_OTA_TOKEN in the server's .env"));
    }
    if !token.is_empty() && (!(32..=256).contains(&token.len())
        || !token.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b))) {
        return Err(BuildFailure::new("Invalid DEVICE_OTA_TOKEN format in .env"));
    }
    if let Some(auth) = gateway {
        let digest = format!("{:x}", Sha256::digest(token.as_bytes()));
        if auth.get("devices").and_then(|devices| devices.get(device)).and_then(Value::as_str) != Some(digest.as_str()) {
            return Err(BuildFailure::new("DEVICE_OTA_TOKEN in .env does not match the gateway entry for DEVICE_ID"));
        }
    }
    Ok(())
}

fn apply_device_certificates(command: &mut Command) -> Result<(), BuildFailure> {
    for kind in ["CA", "CERT", "KEY"] {
        let file_setting = format!("DEVICE_MQTT_{kind}_FILE");
        let pem_setting = format!("DEVICE_MQTT_{kind}_PEM");
        if let Some(file) = nonempty_env(&file_setting) {
            if nonempty_env(&pem_setting).is_some() {
                return Err(BuildFailure::new(format!(
                    "Set either {file_setting} or {pem_setting}, not both"
                )));
            }
            let path = PathBuf::from(file);
            let path = if path.is_absolute() {
                path
            } else {
                Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join(path)
            };
            let metadata = std::fs::metadata(&path).map_err(|_| {
                BuildFailure::new(format!("{file_setting} is missing or unreadable"))
            })?;
            if !metadata.is_file() || metadata.len() > 65536 {
                return Err(BuildFailure::new(format!(
                    "{file_setting} must be a PEM file of at most 64 KiB"
                )));
            }
            let pem = std::fs::read_to_string(path)
                .map_err(|_| BuildFailure::new(format!("{file_setting} is not readable UTF-8")))?;
            let marker = if kind == "KEY" {
                "PRIVATE KEY-----"
            } else {
                "-----BEGIN CERTIFICATE-----"
            };
            if !pem.contains(marker) || pem.contains('\0') {
                return Err(BuildFailure::new(format!(
                    "{file_setting} is not the expected PEM certificate/key"
                )));
            }
            command.env(pem_setting, pem);
        }
    }
    Ok(())
}

fn nonempty_env(name: &str) -> Option<String> {
    env::var(name)
        .ok()
        .map(|value| value.trim().to_owned())
        .filter(|value| !value.is_empty())
}

impl LocalFirmwareBuilder {
    pub fn new(
        build_dir: PathBuf,
        runtime_template_dir: PathBuf,
        cargo_target_dir: PathBuf,
        esp_idf_tools_dir: Option<PathBuf>,
        python_path: Option<PathBuf>,
        public_base_url: String,
        rust_toolchain: Option<String>,
    ) -> Self {
        Self {
            build_dir,
            runtime_template_dir,
            cargo_target_dir,
            esp_idf_tools_dir,
            python_path,
            public_base_url,
            rust_toolchain,
            managed_environment: ManagedFirmwareEnvironment::load(),
            build_lock: Arc::new(Mutex::new(())),
        }
    }

    async fn verify_tool(
        &self,
        name: &str,
        logs: &UnboundedSender<String>,
    ) -> Result<(), BuildFailure> {
        let mut command = Command::new(name);
        command.arg("--version");
        self.apply_toolchain(&mut command);
        let output = command.output().await.map_err(|error| BuildFailure {
            message: format!("{name} is not installed or not available on PATH"),
            details: Some(error.to_string()),
            exit_code: None,
        })?;
        if !output.status.success() {
            let details = String::from_utf8_lossy(&output.stderr).trim().to_owned();
            return Err(BuildFailure {
                message: format!("{name} is installed but its toolchain check failed"),
                details: (!details.is_empty()).then_some(details),
                exit_code: output.status.code(),
            });
        }
        let version = String::from_utf8_lossy(&output.stdout).trim().to_owned();
        let _ = logs.send(format!("Tooling: {version}"));
        Ok(())
    }

    fn apply_toolchain(&self, command: &mut Command) {
        if let Some(toolchain) = self.rust_toolchain.as_deref() {
            if !toolchain.is_empty() {
                command.env("RUSTUP_TOOLCHAIN", toolchain);
            }
        }
    }

    fn apply_esp_idf_environment(&self, command: &mut Command) -> Result<(), BuildFailure> {
        if let Some(directory) = self.esp_idf_tools_dir.as_ref() {
            command.env(
                "ESP_IDF_TOOLS_INSTALL_DIR",
                format!("custom:{}", directory.display()),
            );
        }
        if let Some(python) = self.python_path.as_ref() {
            let python_dir = python.parent().ok_or_else(|| {
                BuildFailure::new("OTA_PYTHON_PATH does not have a parent directory")
            })?;
            let mut paths = vec![python_dir.to_path_buf()];
            if let Some(existing) = env::var_os("PATH") {
                paths.extend(env::split_paths(&existing));
            }
            let joined = env::join_paths(paths).map_err(|error| BuildFailure {
                message: "Could not prepare PATH for the configured Python executable".to_owned(),
                details: Some(error.to_string()),
                exit_code: None,
            })?;
            command.env("PATH", joined);
        }
        Ok(())
    }

    fn target_spec(target: &str) -> Result<TargetSpec, BuildFailure> {
        match target {
            "esp32s3" => Ok(TargetSpec {
                rust_target: "xtensa-esp32s3-espidf",
                espflash_chip: "esp32s3",
            }),
            _ => Err(BuildFailure::new(format!(
                "Unsupported firmware target: {target}"
            ))),
        }
    }
}

struct TargetSpec {
    rust_target: &'static str,
    espflash_chip: &'static str,
}

#[async_trait]
impl FirmwareBuilder for LocalFirmwareBuilder {
    async fn build(
        &self,
        request: BuildRequest,
        logs: UnboundedSender<String>,
    ) -> Result<BuildArtifact, BuildFailure> {
        let spec = Self::target_spec(&request.target)?;
        for tool in ["cargo", "rustc", "espflash"] {
            self.verify_tool(tool, &logs).await?;
        }

        let inspection = inspect_project(&request.project_dir).map_err(|error| BuildFailure {
            message: error.message,
            details: error.details,
            exit_code: None,
        })?;
        let managed_application = matches!(inspection.kind, ProjectKind::ManagedApplication);
        let build_source = match inspection.kind {
            ProjectKind::Standalone => {
                let _ = logs.send(
                    "Project mode: standalone firmware (the project must retain its own OTA client)"
                        .to_owned(),
                );
                request.project_dir.clone()
            }
            ProjectKind::ManagedApplication => {
                let package_name = inspection.package_name.ok_or_else(|| {
                    BuildFailure::new("Managed application package name is missing")
                })?;
                let entrypoint = inspection.entrypoint.ok_or_else(|| {
                    BuildFailure::new("Managed application entrypoint is missing")
                })?;
                let _ = logs.send(format!(
                    "Function application entrypoint: {} (API v2)",
                    entrypoint.display()
                ));
                let destination = request.project_dir.join(".ota-managed-runtime");
                let runtime_template = self.runtime_template_dir.clone();
                let uploaded_project = request.project_dir.clone();
                let destination_for_worker = destination.clone();
                let package_for_worker = package_name.clone();
                let _ = logs.send(format!(
                    "Project mode: managed application ({package_name})"
                ));
                let _ = logs.send(format!(
                    "Composing with stable runtime: {}",
                    runtime_template.display()
                ));
                tokio::task::spawn_blocking(move || {
                    compose_managed_project(
                        &runtime_template,
                        &uploaded_project,
                        &destination_for_worker,
                        &package_for_worker,
                        &entrypoint,
                    )
                })
                .await
                .map_err(|error| BuildFailure {
                    message: "Managed build workspace task failed".to_owned(),
                    details: Some(error.to_string()),
                    exit_code: None,
                })?
                .map_err(|error| BuildFailure {
                    message: error.message,
                    details: error.details,
                    exit_code: None,
                })?;
                destination
            }
        };

        // esp-idf-sys rejects long Windows OUT_DIR paths. All local builds use a
        // deliberately short configured Cargo target directory. The lock keeps
        // composition-to-image generation isolated when builds are queued at once.
        let _build_guard = self.build_lock.lock().await;
        let target_dir = &self.cargo_target_dir;
        // The Windows Xtensa linker can exceed the process command-line limit
        // when thin LTO emits many object files for the composed binary.
        let short_link = cfg!(windows) && managed_application;
        let subcommand = if short_link { "rustc" } else { "build" };
        let _ = logs.send(format!("Cargo output directory: {}", target_dir.display()));
        let _ = logs.send(format!(
            "$ cargo {subcommand} --release --target {}{}",
            spec.rust_target, if short_link { " -- -C codegen-units=1" } else { "" }
        ));
        let mut cargo = Command::new("cargo");
        cargo
            .arg(subcommand)
            .arg("--release")
            .arg("--target")
            .arg(spec.rust_target)
            // The human diagnostics remain on stderr. JSON artifact messages
            // identify the executable produced by this build, even when Cargo
            // reuses cached dependencies in a shared target directory.
            .arg("--message-format=json-render-diagnostics")
            .current_dir(&build_source)
            .env("CARGO_TARGET_DIR", target_dir)
            .env("FIRMWARE_VERSION", &request.version)
            .env("OTA_SERVER_URL", &self.public_base_url);
        let identity = if managed_application {
            if short_link {
                std::fs::create_dir_all(target_dir).map_err(|e| BuildFailure::new(e.to_string()))?;
                cargo.args(["--", "-C", "codegen-units=1"]).env("TEMP", target_dir).env("TMP", target_dir);
            }
            let identity = self.managed_environment.apply(&mut cargo, &self.public_base_url)?;
            let _ = logs.send(
                "Managed firmware network configuration loaded from the server environment"
                    .to_owned(),
            );
            identity
        } else {
            None
        };
        self.apply_esp_idf_environment(&mut cargo)?;
        if let Some(directory) = self.esp_idf_tools_dir.as_ref() {
            let _ = logs.send(format!("ESP-IDF tools directory: {}", directory.display()));
        }
        if self.python_path.is_some() {
            let _ = logs.send("Configured base Python added to the build PATH".to_owned());
        }
        self.apply_toolchain(&mut cargo);
        let (cargo_status, artifacts) =
            run_logged(cargo, logs.clone(), Some(build_source.join("Cargo.toml"))).await?;
        if !cargo_status.success() {
            return Err(BuildFailure::command_failed("Cargo build", cargo_status));
        }

        let release_dir = target_dir.join(spec.rust_target).join("release");
        let elf_path = select_elf(&release_dir, artifacts).await?;
        let _ = logs.send(format!("ELF: {}", elf_path.display()));

        let short_id = request.build_id.chars().take(8).collect::<String>();
        let filename = format!(
            "firmware-{}-v{}-{}.bin",
            sanitize_component(&request.project_name),
            sanitize_component(&request.version),
            short_id
        );
        let output_path = self.build_dir.join(&filename);
        let _ = logs.send("Generating ESP-IDF OTA application image...".to_owned());
        let _ = logs.send(format!(
            "$ espflash save-image --chip {} --format esp-idf <ELF> {}",
            spec.espflash_chip, filename
        ));

        let mut espflash = Command::new("espflash");
        espflash
            .arg("save-image")
            .arg("--chip")
            .arg(spec.espflash_chip)
            .arg("--format")
            .arg("esp-idf")
            .arg(&elf_path)
            .arg(&output_path)
            .current_dir(&build_source);
        let (image_status, _) = run_logged(espflash, logs.clone(), None).await?;
        if !image_status.success() {
            return Err(BuildFailure::command_failed(
                "espflash save-image",
                image_status,
            ));
        }

        match tokio::fs::metadata(&output_path).await {
            Ok(metadata) if metadata.len() > 0 && (!managed_application || metadata.len() <= 0x1e0000) => {
                if let Some(identity) = identity {
                    identity.save(&output_path).await
                        .map_err(|_| BuildFailure::new("Could not save the OTA build identity"))?;
                }
                Ok(BuildArtifact {
                path: output_path,
                filename,
                exit_code: image_status.code(),
                })
            }
            Ok(_) => Err(BuildFailure::new(
                "OTA image is empty or exceeds the managed ESP32 OTA slot size",
            )),
            Err(error) => Err(BuildFailure {
                message: "espflash did not create the expected OTA image".to_owned(),
                details: Some(error.to_string()),
                exit_code: image_status.code(),
            }),
        }
    }
}

async fn run_logged(
    mut command: Command,
    logs: UnboundedSender<String>,
    cargo_manifest: Option<PathBuf>,
) -> Result<(ExitStatus, Vec<PathBuf>), BuildFailure> {
    command.stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = command.spawn().map_err(|error| BuildFailure {
        message: "Could not start build process".to_owned(),
        details: Some(error.to_string()),
        exit_code: None,
    })?;

    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| BuildFailure::new("Could not capture build stdout"))?;
    let stderr = child
        .stderr
        .take()
        .ok_or_else(|| BuildFailure::new("Could not capture build stderr"))?;

    let stdout_task = tokio::spawn(forward_lines(stdout, logs.clone(), cargo_manifest));
    let stderr_task = tokio::spawn(forward_lines(stderr, logs, None));
    let status = child.wait().await.map_err(|error| BuildFailure {
        message: "Could not wait for build process".to_owned(),
        details: Some(error.to_string()),
        exit_code: None,
    })?;
    let artifacts = stdout_task.await.map_err(|error| BuildFailure {
        message: "Could not finish reading Cargo build output".to_owned(),
        details: Some(error.to_string()),
        exit_code: status.code(),
    })?;
    let _ = stderr_task.await;
    Ok((status, artifacts))
}

async fn forward_lines<R>(
    reader: R,
    logs: UnboundedSender<String>,
    cargo_manifest: Option<PathBuf>,
) -> Vec<PathBuf>
where
    R: AsyncRead + Unpin,
{
    let mut artifacts = Vec::new();
    let mut lines = BufReader::new(reader).lines();
    loop {
        match lines.next_line().await {
            Ok(Some(line)) => {
                if let Some(manifest) = cargo_manifest.as_deref() {
                    if let Some(message) = parse_cargo_line(&line, manifest) {
                        match message {
                            CargoLine::Artifact(path) => artifacts.push(path),
                            CargoLine::Diagnostic(rendered) => {
                                for line in rendered.lines() {
                                    let _ = logs.send(line.to_owned());
                                }
                            }
                            CargoLine::Other => {}
                        }
                        continue;
                    }
                }
                let _ = logs.send(line);
            }
            Ok(None) => break,
            Err(error) => {
                let _ = logs.send(format!("Log stream error: {error}"));
                break;
            }
        }
    }
    artifacts
}

enum CargoLine {
    Artifact(PathBuf),
    Diagnostic(String),
    Other,
}

fn parse_cargo_line(line: &str, expected_manifest: &Path) -> Option<CargoLine> {
    let value: Value = serde_json::from_str(line).ok()?;
    match value.get("reason")?.as_str()? {
        "compiler-artifact" => {
            let is_binary = value
                .pointer("/target/kind")
                .and_then(Value::as_array)
                .is_some_and(|kinds| kinds.iter().any(|kind| kind.as_str() == Some("bin")));
            if !is_binary {
                return Some(CargoLine::Other);
            }
            let Some(manifest) = value.get("manifest_path").and_then(Value::as_str) else {
                return Some(CargoLine::Other);
            };
            if !same_manifest(Path::new(manifest), expected_manifest) {
                return Some(CargoLine::Other);
            }
            Some(
                value
                    .get("executable")
                    .and_then(Value::as_str)
                    .map(|path| CargoLine::Artifact(PathBuf::from(path)))
                    .unwrap_or(CargoLine::Other),
            )
        }
        "compiler-message" => Some(
            value
                .pointer("/message/rendered")
                .and_then(Value::as_str)
                .map(|text| CargoLine::Diagnostic(text.to_owned()))
                .unwrap_or(CargoLine::Other),
        ),
        _ => Some(CargoLine::Other),
    }
}

fn same_manifest(candidate: &Path, expected: &Path) -> bool {
    match (candidate.canonicalize(), expected.canonicalize()) {
        (Ok(candidate), Ok(expected)) => candidate == expected,
        _ => false,
    }
}

async fn select_elf(
    release_dir: &Path,
    mut artifacts: Vec<PathBuf>,
) -> Result<PathBuf, BuildFailure> {
    artifacts.sort();
    artifacts.dedup();
    if artifacts.len() != 1 {
        return Err(BuildFailure {
            message: if artifacts.is_empty() {
                "Cargo succeeded but did not report an ESP application executable".to_owned()
            } else {
                "Cargo reported multiple application executables".to_owned()
            },
            details: Some(format!(
                "Expected one binary from the uploaded project in {}. If the project has multiple binaries, select a single firmware binary in Cargo.toml.",
                release_dir.display()
            )),
            exit_code: Some(0),
        });
    }
    let path = artifacts.pop().expect("one artifact was checked above");
    let canonical_release = tokio::fs::canonicalize(release_dir)
        .await
        .map_err(|error| BuildFailure {
            message: "Cargo succeeded but the target release directory was not found".to_owned(),
            details: Some(error.to_string()),
            exit_code: Some(0),
        })?;
    let canonical_path = tokio::fs::canonicalize(&path)
        .await
        .map_err(|error| BuildFailure {
            message: "Cargo reported an executable that does not exist".to_owned(),
            details: Some(error.to_string()),
            exit_code: Some(0),
        })?;
    let metadata = tokio::fs::metadata(&canonical_path)
        .await
        .map_err(|error| BuildFailure {
            message: "Could not inspect the Cargo executable".to_owned(),
            details: Some(error.to_string()),
            exit_code: Some(0),
        })?;
    if !canonical_path.starts_with(&canonical_release) || !metadata.is_file() || metadata.len() == 0
    {
        return Err(BuildFailure::new(
            "Cargo executable is empty or outside the configured target release directory",
        ));
    }
    Ok(canonical_path)
}

#[cfg(test)]
mod tests {
    use std::{fs, path::Path};

    use tempfile::tempdir;

    use super::{CargoLine, parse_cargo_line, select_elf};

    #[test]
    fn protected_build_rejects_missing_or_wrong_device_token() {
        use sha2::{Digest, Sha256};
        let token = "fixture-token-for-node-a-0123456789";
        let auth = serde_json::json!({"devices":{"node-a":format!("{:x}", Sha256::digest(token.as_bytes()))}});
        assert!(super::validate_ota_credential("node-a", "", Some(&auth)).is_err());
        assert!(super::validate_ota_credential("node-b", token, Some(&auth)).is_err());
        assert!(super::validate_ota_credential("node-a", token, Some(&auth)).is_ok());
        assert!(super::validate_ota_credential("", "", None).is_ok());
    }

    #[test]
    fn managed_wifi_is_optional_and_preserves_literal_credentials() {
        let mut command = tokio::process::Command::new("cargo");
        super::ManagedFirmwareEnvironment::default().apply_wifi_bootstrap(&mut command);
        let values: std::collections::HashMap<_, _> = command.as_std().get_envs().collect();
        assert_eq!(values[std::ffi::OsStr::new("WIFI_SSID")], Some(std::ffi::OsStr::new("")));
        assert_eq!(values[std::ffi::OsStr::new("WIFI_PASS")], Some(std::ffi::OsStr::new("")));
        let settings = super::ManagedFirmwareEnvironment {
            wifi_ssid: Some(" network ".into()), wifi_password: Some(" password ".into()),
            ..Default::default()
        };
        settings.apply_wifi_bootstrap(&mut command);
        let values: std::collections::HashMap<_, _> = command.as_std().get_envs().collect();
        assert_eq!(values[std::ffi::OsStr::new("WIFI_SSID")], Some(std::ffi::OsStr::new(" network ")));
        assert_eq!(values[std::ffi::OsStr::new("WIFI_PASS")], Some(std::ffi::OsStr::new(" password ")));
    }

    #[test]
    fn cargo_messages_only_select_current_projects_binary() {
        let temp = tempdir().expect("temporary directory");
        let current = temp.path().join("current/Cargo.toml");
        let stale = temp.path().join("stale/Cargo.toml");
        fs::create_dir_all(current.parent().expect("current directory")).expect("current dir");
        fs::create_dir_all(stale.parent().expect("stale directory")).expect("stale dir");
        fs::write(&current, "[package]\nname='current'\nversion='0.1.0'\n").expect("manifest");
        fs::write(&stale, "[package]\nname='stale'\nversion='0.1.0'\n").expect("manifest");

        let artifact = |manifest: &Path, kind: &str, executable: &str| {
            serde_json::json!({
                "reason": "compiler-artifact",
                "manifest_path": manifest,
                "target": {"kind": [kind]},
                "executable": executable,
                "fresh": true
            })
            .to_string()
        };
        assert!(matches!(
            parse_cargo_line(&artifact(&stale, "bin", "stale.elf"), &current),
            Some(CargoLine::Other)
        ));
        assert!(matches!(
            parse_cargo_line(&artifact(&current, "lib", "library.rlib"), &current),
            Some(CargoLine::Other)
        ));
        assert!(matches!(
            parse_cargo_line(&artifact(&current, "bin", "current.elf"), &current),
            Some(CargoLine::Artifact(path)) if path == Path::new("current.elf")
        ));
    }

    #[test]
    fn cargo_diagnostics_remain_readable() {
        let line = serde_json::json!({
            "reason": "compiler-message",
            "message": {"rendered": "error[E0425]: missing symbol\n --> src/main.rs:1:1\n"}
        })
        .to_string();
        assert!(matches!(
            parse_cargo_line(&line, Path::new("Cargo.toml")),
            Some(CargoLine::Diagnostic(text)) if text.contains("error[E0425]")
        ));
    }

    #[tokio::test]
    async fn never_selects_a_larger_stale_elf() {
        let temp = tempdir().expect("temporary directory");
        let release = temp.path().join("release");
        fs::create_dir_all(&release).expect("release directory");
        let current = release.join("current");
        let stale = release.join("stale");
        fs::write(&current, b"small current ELF").expect("current ELF");
        fs::write(&stale, vec![0_u8; 2048]).expect("stale ELF");

        let selected = select_elf(&release, vec![current.clone()])
            .await
            .expect("reported ELF should be selected");
        assert_eq!(
            selected,
            current.canonicalize().expect("canonical current ELF")
        );
        assert!(select_elf(&release, vec![]).await.is_err());
        assert!(select_elf(&release, vec![current, stale]).await.is_err());
    }
}
