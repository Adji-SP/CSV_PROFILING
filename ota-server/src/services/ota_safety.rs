use std::{env, path::Path};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use crate::{errors::{ApiError, ApiResult}, models::Firmware};

#[derive(Serialize, Deserialize)]
pub struct BuildIdentity {
    device_id: String,
    token_hash: String,
    origin: String,
    image_hash: String,
}

impl BuildIdentity {
    pub fn new(device: &str, token: &str, origin: &str) -> Self {
        Self {
            device_id: device.into(),
            token_hash: format!("{:x}", Sha256::digest(token.as_bytes())),
            origin: origin.trim_end_matches('/').into(),
            image_hash: String::new(),
        }
    }

    pub async fn save(mut self, path: &Path) -> Result<(), std::io::Error> {
        self.image_hash = super::hashing::sha256_file(path).await
            .map_err(|_| std::io::Error::other("Cannot hash OTA image"))?;
        let bytes = serde_json::to_vec(&self).map_err(std::io::Error::other)?;
        tokio::fs::write(path.with_extension("ota-identity.json"), bytes).await
    }
}

pub async fn check(firmware: &Firmware, device: &str, url: &str) -> ApiResult<()> {
    let origin = url.trim_end_matches('/');
    if !env::var("GATEWAY_PUBLIC_URL").is_ok_and(|v| v.trim_end_matches('/') == origin)
        && !origin.strip_prefix("https://").is_some_and(|host| host.ends_with(".ts.net"))
    {
        return Ok(());
    }
    let reject = || ApiError::conflict("OTA_BUILD_IDENTITY",
        "Firmware identity cannot be verified for this device. Build a fresh managed image using its current .env credentials.");
    let path = Path::new(&firmware.path);
    let ticket: BuildIdentity = serde_json::from_slice(
        &tokio::fs::read(path.with_extension("ota-identity.json")).await.map_err(|_| reject())?,
    ).map_err(|_| reject())?;
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
    let registry = env::var("GATEWAY_AUTH_FILE").ok().filter(|v| !v.is_empty())
        .unwrap_or_else(|| "data/private/dashboard-auth.json".into());
    let auth: serde_json::Value = serde_json::from_slice(
        &tokio::fs::read(root.join(registry)).await.map_err(|_| reject())?,
    ).map_err(|_| reject())?;
    if ticket.device_id != device || ticket.origin != origin || ticket.image_hash != firmware.sha256
        || auth["devices"][device].as_str() != Some(ticket.token_hash.as_str()) {
        return Err(reject());
    }
    Ok(())
}
