use crate::ble::{
    Base64HexBytes, SetElementToggle, SetHumidifierMode, SetHumidifierNightlightParams,
};
use crate::lan_api::{
    Client as LanClient, DeviceColor, DeviceStatus as LanDeviceStatus, LanDevice,
};
use crate::platform_api::{
    rate_limit_of, DeviceCapability, DeviceType, GoveeApiClient, MusicModeSettings,
};
use crate::service::coordinator::Coordinator;
use crate::service::device::Device;
use crate::service::hass::{topic_safe_id, HassClient};
use crate::service::iot::IotClient;
use crate::service::poll_backoff::PollBackoff;
use crate::temperature::{TemperatureScale, TemperatureValue};
use crate::undoc_api::{DeviceEntry, GoveeUndocumentedApi};
use anyhow::Context;
use serde::{Deserialize, Serialize};
use serde_json::Value as JsonValue;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Instant;
use tokio::sync::{
    MappedMutexGuard, Mutex, MutexGuard, OwnedMutexGuard, OwnedSemaphorePermit, Semaphore,
};
use tokio::time::{sleep, Duration};

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct SceneCatalogCategory {
    pub name: String,
    pub scenes: Vec<SceneCatalogEntry>,
}

#[derive(Clone, Debug)]
pub struct SceneCatalogCache {
    /// Platform-capability fingerprint at fetch time. Used to detect when platform
    /// device metadata has arrived/changed so a cached catalog can be refreshed.
    pub platform_signature: Option<String>,
    pub categories: Vec<SceneCatalogCategory>,
}

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct SceneCatalogEntry {
    pub name: String,
    pub icon_urls: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hint: Option<String>,
}

#[derive(Default)]
pub struct State {
    devices_by_id: Mutex<HashMap<String, Device>>,
    semaphore_by_id: Mutex<HashMap<String, Arc<Semaphore>>>,
    control_generation_by_id: Mutex<HashMap<String, u64>>,
    music_sensitivity_publish_by_id: Mutex<HashMap<String, Arc<Mutex<()>>>>,
    lan_client: Mutex<Option<LanClient>>,
    platform_client: Mutex<Option<GoveeApiClient>>,
    platform_poll_backoff: Mutex<PollBackoff>,
    undoc_client: Mutex<Option<GoveeUndocumentedApi>>,
    iot_client: Mutex<Option<IotClient>>,
    hass_client: Mutex<Option<HassClient>>,
    hass_discovery_prefix: Mutex<String>,
    /// The devices that Home Assistant has been told about.
    /// None until the first registration.
    announced_device_ids: Mutex<Option<HashSet<String>>>,
    temperature_scale: Mutex<TemperatureScale>,
}

pub type StateHandle = Arc<State>;

impl State {
    pub fn new() -> Self {
        Self::default()
    }

    pub async fn set_temperature_scale(&self, scale: TemperatureScale) {
        *self.temperature_scale.lock().await = scale;
    }

    pub async fn get_temperature_scale(&self) -> TemperatureScale {
        *self.temperature_scale.lock().await
    }

    pub async fn set_hass_disco_prefix(&self, prefix: String) {
        *self.hass_discovery_prefix.lock().await = prefix;
    }

    pub async fn get_hass_disco_prefix(&self) -> String {
        self.hass_discovery_prefix.lock().await.to_string()
    }

    /// Returns a mutable version of the specified device, creating
    /// an entry for it if necessary.
    pub async fn device_mut(&self, sku: &str, id: &str) -> MappedMutexGuard<'_, Device> {
        let devices = self.devices_by_id.lock().await;
        MutexGuard::map(devices, |devices| {
            devices
                .entry(id.to_string())
                .or_insert_with(|| Device::new(sku, id))
        })
    }

    pub async fn devices(&self) -> Vec<Device> {
        self.devices_by_id.lock().await.values().cloned().collect()
    }

    /// Returns an immutable copy of the specified Device
    pub async fn device_by_id(&self, id: &str) -> Option<Device> {
        let devices = self.devices_by_id.lock().await;
        devices.get(id).cloned()
    }

    /// Read the effective Platform music sensitivity without cloning the
    /// device's capabilities, undocumented metadata, or scene catalog.
    pub(crate) async fn device_music_sensitivity(&self, id: &str) -> Option<u8> {
        self.devices_by_id
            .lock()
            .await
            .get(id)
            .map(Device::music_sensitivity)
    }

    /// Read the raw stored preference while preserving the distinction between
    /// a missing device (`None`) and a device whose value is still unknown
    /// (`Some(None)`).
    pub(crate) async fn device_music_sensitivity_value(&self, id: &str) -> Option<Option<u8>> {
        self.devices_by_id
            .lock()
            .await
            .get(id)
            .map(Device::music_sensitivity_value)
    }

    async fn semaphore_for_device(&self, device: &Device) -> Arc<Semaphore> {
        self.semaphore_by_id
            .lock()
            .await
            .entry(device.id.clone())
            .or_insert_with(|| Arc::new(Semaphore::new(1)))
            .clone()
    }

    /// Count a new control request. Background work such as a brightness
    /// transition stops once it is no longer the latest.
    async fn next_control_generation(&self, id: &str) -> u64 {
        let mut generations = self.control_generation_by_id.lock().await;
        let generation = generations.entry(id.to_string()).or_default();
        *generation += 1;
        *generation
    }

    pub async fn control_generation(&self, id: &str) -> u64 {
        self.control_generation_by_id
            .lock()
            .await
            .get(id)
            .copied()
            .unwrap_or_default()
    }

    /// Serialize a local preference update with device controls without
    /// scheduling the post-control device poll that [`Self::resolve_device_for_control`]
    /// intentionally creates for actual hardware commands.
    pub(crate) async fn acquire_device_update_permit(
        &self,
        device: &Device,
    ) -> anyhow::Result<OwnedSemaphorePermit> {
        Ok(self
            .semaphore_for_device(device)
            .await
            .acquire_owned()
            .await?)
    }

    /// Order sensitivity state publications without holding the device-control
    /// semaphore across broker I/O. These are distinct invariants: hardware
    /// commands need mutual exclusion, while state echoes need newest-last
    /// publication order.
    pub(crate) async fn lock_music_sensitivity_publication(
        &self,
        device_id: &str,
    ) -> OwnedMutexGuard<()> {
        let lock = self
            .music_sensitivity_publish_by_id
            .lock()
            .await
            .entry(device_id.to_string())
            .or_insert_with(|| Arc::new(Mutex::new(())))
            .clone();
        lock.lock_owned().await
    }

    pub async fn resolve_device_read_only(self: &Arc<Self>, label: &str) -> anyhow::Result<Device> {
        self.resolve_device(label)
            .await
            .ok_or_else(|| anyhow::anyhow!("device '{label}' not found"))
    }

    /// Resolve a device based on its label.
    /// Assuming the device is found, returns a Coordinator, which is a
    /// struct that ensures that only one task at a time can be processing
    /// control requests for a device.
    /// This method will not return until the calling task is permitted
    /// to proceed with its control attempt.
    pub async fn resolve_device_for_control(
        self: &Arc<Self>,
        label: &str,
    ) -> anyhow::Result<Coordinator> {
        let device = self
            .resolve_device(label)
            .await
            .ok_or_else(|| anyhow::anyhow!("device '{label}' not found"))?;
        let generation = self.next_control_generation(&device.id).await;
        let semaphore = self.semaphore_for_device(&device).await;
        let permit = semaphore.acquire_owned().await?;
        let (tx, rx) = tokio::sync::oneshot::channel();

        // Schedule a task that will poll the device a short
        // time after the Coordinator is dropped, to reconcile
        // any changed state
        let state = self.clone();
        let device_id = device.id.to_string();
        tokio::spawn(async move {
            let _ = rx.await;
            state.poll_after_control(device_id).await
        });

        Ok(Coordinator::new(device, permit, tx, generation))
    }

    /// Resolve a device for serialized control without scheduling a follow-up poll.
    ///
    /// Segment color/brightness commands are optimistic in Home Assistant. Polling
    /// the platform API after each segment update returns only a device-level light
    /// state rather than the per-segment state, which can make Home Assistant and
    /// subsequent controls reconcile against misleading whole-device color data.
    pub async fn resolve_device_for_control_without_poll(
        self: &Arc<Self>,
        label: &str,
    ) -> anyhow::Result<Coordinator> {
        let device = self
            .resolve_device(label)
            .await
            .ok_or_else(|| anyhow::anyhow!("device '{label}' not found"))?;
        let generation = self.next_control_generation(&device.id).await;
        let semaphore = self.semaphore_for_device(&device).await;
        let permit = semaphore.acquire_owned().await?;

        Ok(Coordinator::new_without_poll(device, permit, generation))
    }

    /// Resolve a device using its name, computed name, id or label,
    /// ignoring case.
    pub async fn resolve_device(&self, label: &str) -> Option<Device> {
        let devices = self.devices_by_id.lock().await;

        // Try by id first
        if let Some(device) = devices.get(label) {
            return Some(device.clone());
        }

        for d in devices.values() {
            if d.name().eq_ignore_ascii_case(label)
                || d.id.eq_ignore_ascii_case(label)
                || topic_safe_id(d).eq_ignore_ascii_case(label)
                || d.ip_addr()
                    .map(|ip| ip.to_string().eq_ignore_ascii_case(label))
                    .unwrap_or(false)
                || d.computed_name().eq_ignore_ascii_case(label)
            {
                return Some(d.clone());
            }
        }

        None
    }

    pub async fn note_announced_devices(&self, ids: impl IntoIterator<Item = String>) {
        self.announced_device_ids
            .lock()
            .await
            .get_or_insert_with(HashSet::new)
            .extend(ids);
    }

    /// Devices that turned up after Home Assistant was told about the others.
    /// Empty before the first registration, which covers all of them.
    pub async fn unannounced_devices(&self) -> Vec<Device> {
        let announced = self.announced_device_ids.lock().await;
        let Some(announced) = announced.as_ref() else {
            return vec![];
        };
        self.devices_by_id
            .lock()
            .await
            .values()
            .filter(|d| d.is_announceable() && !announced.contains(&d.id))
            .cloned()
            .collect()
    }

    pub async fn set_hass_client(&self, client: HassClient) {
        self.hass_client.lock().await.replace(client);
    }

    pub async fn get_hass_client(&self) -> Option<HassClient> {
        self.hass_client.lock().await.clone()
    }

    pub async fn set_iot_client(&self, client: IotClient) {
        self.iot_client.lock().await.replace(client);
    }

    pub async fn get_iot_client(&self) -> Option<IotClient> {
        self.iot_client.lock().await.clone()
    }

    pub async fn set_lan_client(&self, client: LanClient) {
        self.lan_client.lock().await.replace(client);
    }

    pub async fn get_lan_client(&self) -> Option<LanClient> {
        self.lan_client.lock().await.clone()
    }

    pub async fn set_platform_client(&self, client: GoveeApiClient) {
        self.platform_client.lock().await.replace(client);
    }

    pub async fn get_platform_client(&self) -> Option<GoveeApiClient> {
        self.platform_client.lock().await.clone()
    }

    pub async fn set_undoc_client(&self, client: GoveeUndocumentedApi) {
        self.undoc_client.lock().await.replace(client);
    }

    #[allow(dead_code)]
    pub async fn get_undoc_client(&self) -> Option<GoveeUndocumentedApi> {
        self.undoc_client.lock().await.clone()
    }

    /// The AWS IoT client to send this device a command with. While its
    /// connection is down and the Platform API can carry the command instead,
    /// there is none.
    async fn iot_for_command(&self, device: &Device) -> Option<IotClient> {
        let iot = self.get_iot_client().await?;
        if !iot.is_connected()
            && device.http_device_info.is_some()
            && self.get_platform_client().await.is_some()
        {
            log::info!("AWS IoT is disconnected, so it is not used to control {device}");
            return None;
        }
        Some(iot)
    }

    /// Returns what we need to talk to the device via IoT,
    /// if that is possible
    async fn iot_device<'a>(&self, device: &'a Device) -> Option<(IotClient, &'a DeviceEntry)> {
        let iot = self
            .get_iot_client()
            .await
            .filter(IotClient::is_connected)?;
        let info = device.undoc_device_info.as_ref()?;
        iot.is_device_compatible(&info.entry)
            .then_some((iot, &info.entry))
    }

    pub async fn poll_iot_api(self: &Arc<Self>, device: &Device) -> anyhow::Result<bool> {
        let Some((iot, entry)) = self.iot_device(device).await else {
            return Ok(false);
        };
        let device_state = device.device_state();
        log::info!("requesting update via IoT MQTT {device} {device_state:?}");
        match iot
            .request_status_update(entry)
            .await
            .context("iot.request_status_update")
        {
            Err(err) => {
                log::error!("Failed: {err:#}");
                Ok(false)
            }
            Ok(()) => {
                // The response will come in async via the mqtt loop in iot.rs
                // However, if the device is offline, nothing will change our state.
                // Let's explicitly mark the device as having been polled so that
                // we don't keep sending a request every minute.
                self.device_mut(&device.sku, &device.id)
                    .await
                    .set_last_polled();
                Ok(true)
            }
        }
    }

    /// Hydrate H2800 hardware state and settings over AWS IoT MQTT.
    ///
    /// Runs independently of `poll_iot_api` so LAN-enabled H2800 units still
    /// hydrate both their `status` op frames (3 zone toggles `aa 36`, gradient
    /// `aa 05 15`, power-off memory `aa 41`, ambient brightness preference
    /// `aa 4b`) and the `ptReal`-only settings registers (`aa 48` button
    /// indicator and `aa 47 01` mmWave radar schedule).
    pub async fn poll_h2800_settings(self: &Arc<Self>, device: &Device) -> anyhow::Result<()> {
        if !device.supports_h2800_hardware_settings() || !device.h2800_settings_poll_due() {
            return Ok(());
        }
        let Some((iot, entry)) = self.iot_device(device).await else {
            return Ok(());
        };

        log::trace!("requesting H2800 settings readback via IoT MQTT {device}");
        self.device_mut(&device.sku, &device.id)
            .await
            .set_last_h2800_settings_poll();
        // When LAN is active, `poll_single_device` skips `poll_iot_api`, so ask
        // for an IoT `status` snapshot here to populate zones, gradient,
        // power-off memory, and ambient brightness preference on startup.
        // IoT-only devices already call `poll_iot_api` right after this.
        if device.lan_device.is_some() {
            iot.request_status_update(entry)
                .await
                .context("iot.request_status_update(h2800 settings)")?;
        }
        let mut queries = crate::ble::query_h2800_button_indicator().base64();
        queries.extend(crate::ble::query_h2800_radar_config().base64());
        iot.send_real(entry, queries)
            .await
            .context("iot.send_real(h2800 settings)")
    }

    /// Ask an energy monitoring plug for its current readings, which
    /// need a much shorter poll interval than the on/off state.
    /// The replies also carry the on/off state, so while the plug
    /// answers, they keep the regular poll in serve.rs from running.
    pub async fn poll_energy_monitoring(self: &Arc<Self>, device: &Device) -> anyhow::Result<()> {
        // If the plug has stopped answering, report its readings
        // as unknown rather than leaving the last ones in place
        let expired = self
            .device_mut(&device.sku, &device.id)
            .await
            .expire_energy_monitoring();
        if expired {
            self.notify_of_state_change(&device.id).await?;
        }

        if !device.energy_monitoring_poll_due() {
            return Ok(());
        }
        let Some((iot, entry)) = self.iot_device(device).await else {
            return Ok(());
        };

        log::trace!("requesting energy monitoring update via IoT MQTT {device}");
        // Record the attempt up front so that an offline device
        // doesn't get a request on every pass of the poll loop.
        // The response will come in async via the mqtt loop in iot.rs
        self.device_mut(&device.sku, &device.id)
            .await
            .set_last_energy_monitoring_poll();
        iot.request_status_update(entry)
            .await
            .context("iot.request_status_update")
    }

    pub async fn poll_platform_api(self: &Arc<Self>, device: &Device) -> anyhow::Result<bool> {
        if let Some(client) = self.get_platform_client().await {
            if let DeviceType::Other(other) = &device.device_type() {
                // Cannot poll an unknown device
                // <https://github.com/wez/govee2mqtt/issues/391>
                // <https://github.com/wez/govee2mqtt/issues/501>
                // <https://github.com/wez/govee2mqtt/issues/394>
                log::trace!("device {device} cannot be polled because it has type Other: {other}");
                return Ok(false);
            }

            if let Some(wait) = self
                .platform_poll_backoff
                .lock()
                .await
                .remaining(Instant::now())
            {
                log::debug!(
                    "not polling {device}: Govee reported too many requests,                      waiting {}s more",
                    wait.as_secs()
                );
                return Ok(false);
            }

            let device_state = device.device_state();
            log::info!("requesting update via Platform API {device} {device_state:?}");
            if let Some(info) = &device.http_device_info {
                let result = client.get_device_state(info).await;
                {
                    let mut backoff = self.platform_poll_backoff.lock().await;
                    match &result {
                        Ok(_) => backoff.succeeded(),
                        Err(err) => {
                            if let Some(pause) = rate_limit_of(err).and_then(|retry_after| {
                                backoff.rate_limited(Instant::now(), retry_after)
                            }) {
                                log::warn!(
                                    "Govee says there were too many requests.                                      Status polling pauses for {} seconds",
                                    pause.as_secs()
                                );
                            }
                        }
                    }
                }
                let http_state = result.context("get_device_state")?;
                log::trace!("updated state for {device}");

                {
                    let mut device = self.device_mut(&device.sku, &device.id).await;
                    device.set_http_device_state(http_state);
                    device.set_last_polled();
                }
                self.notify_of_state_change(&device.id)
                    .await
                    .context("state.notify_of_state_change")?;
                return Ok(true);
            }
        } else {
            log::trace!(
                "device {device} wanted a status update, but there is no platform client available"
            );
        }
        Ok(false)
    }

    async fn poll_lan_api<F: Fn(&LanDeviceStatus) -> bool>(
        self: &Arc<Self>,
        device: &LanDevice,
        acceptor: F,
    ) -> anyhow::Result<()> {
        match self.get_lan_client().await {
            Some(client) => {
                let deadline = Instant::now() + Duration::from_secs(5);
                while Instant::now() <= deadline {
                    let status = client.query_status(device).await?;
                    let accepted = (acceptor)(&status);
                    self.device_mut(&device.sku, &device.device)
                        .await
                        .set_lan_device_status(status);
                    if accepted {
                        break;
                    }
                    sleep(Duration::from_millis(100)).await;
                }
                self.notify_of_state_change(&device.device).await?;
                Ok(())
            }
            None => anyhow::bail!("LAN control unavailable: no LAN client connected"),
        }
    }

    pub async fn device_control<V: Into<JsonValue>>(
        self: &Arc<Self>,
        device: &Device,
        capability: &DeviceCapability,
        value: V,
    ) -> anyhow::Result<()> {
        let value: JsonValue = value.into();
        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to send {value:?} control to {device}");
                client.control_device(info, capability, value).await?;
                return Ok(());
            }
        }

        anyhow::bail!("Unable to use Platform API to control {device}");
    }

    pub async fn device_light_power_on(
        self: &Arc<Self>,
        device: &Device,
        on: bool,
    ) -> anyhow::Result<()> {
        if self
            .try_humidifier_set_nightlight(device, |p| p.on = on)
            .await?
        {
            return Ok(());
        }

        let instance_name = device
            .get_light_power_toggle_instance_name()
            .ok_or_else(|| {
                anyhow::anyhow!(
                    "Unsupported light-only power command for {device}. \
                     Please share the device metadata and state if you report this issue"
                )
            })?;

        if let Some(lan_dev) = &device.lan_device {
            log::info!("Using LAN API to set {device} light power state");
            lan_dev.send_turn(on).await?;
            self.poll_lan_api(lan_dev, |status| status.on == on).await?;
            return Ok(());
        }

        if device.iot_api_supported() {
            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    log::info!("Using IoT API to set {device} light power state");
                    iot.set_power_state(&info.entry, on).await?;
                    return Ok(());
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} light {instance_name} state");
                client.set_toggle_state(info, instance_name, on).await?;
                return Ok(());
            }
        }

        anyhow::bail!("Unable to control light power state for {device}");
    }

    pub async fn device_power_on(
        self: &Arc<Self>,
        device: &Device,
        on: bool,
    ) -> anyhow::Result<()> {
        if let Some(lan_dev) = &device.lan_device {
            log::info!("Using LAN API to set {device} power state");
            lan_dev.send_turn(on).await?;
            self.poll_lan_api(lan_dev, |status| status.on == on).await?;
            return Ok(());
        }

        if device.iot_api_supported() {
            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    log::info!("Using IoT API to set {device} power state");
                    iot.set_power_state(&info.entry, on).await?;
                    return Ok(());
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} power state");
                client.set_power_state(info, on).await?;
                return Ok(());
            }
        }

        anyhow::bail!("Unable to control power state for {device}");
    }

    /// Enter (`on`) or exit (`!on`) the camera "video mode" of an
    /// Envisual/DreamView TV backlight (e.g. H6098). Govee exposes no toggle
    /// capability for this, so we send a captured raw frame over the LAN API if
    /// the device is LAN-reachable, otherwise over the AWS IoT (`ptReal`) path.
    pub async fn device_set_video_mode(
        self: &Arc<Self>,
        device: &Device,
        on: bool,
    ) -> anyhow::Result<()> {
        let commands = if on {
            crate::ble::video_mode_on_frame()
        } else {
            crate::ble::video_mode_off_frame()
        }
        .base64();

        if let Some(lan_dev) = &device.lan_device {
            log::info!("Using LAN API to set {device} video mode -> {on}");
            lan_dev.send_real(commands).await?;
            return Ok(());
        }

        if let Some(iot) = self.get_iot_client().await {
            if let Some(info) = &device.undoc_device_info {
                log::info!("Using IoT API to set {device} video mode -> {on}");
                iot.send_real(&info.entry, commands).await?;
                return Ok(());
            }
        }

        anyhow::bail!("Unable to set video mode for {device}: no LAN or IoT path available");
    }

    pub async fn device_set_brightness(
        self: &Arc<Self>,
        device: &Device,
        percent: u8,
    ) -> anyhow::Result<()> {
        if self
            .try_humidifier_set_nightlight(device, |p| {
                p.brightness = percent;
                p.on = true;
            })
            .await?
        {
            return Ok(());
        }

        if let Some(lan_dev) = &device.lan_device {
            log::info!("Using LAN API to set {device} brightness");
            lan_dev.send_brightness(percent).await?;
            let sent = Instant::now();
            self.poll_lan_api(lan_dev, |status| {
                reads_back(status.brightness.into(), percent.into(), 1, sent.elapsed())
            })
            .await?;
            return Ok(());
        }

        if device.iot_api_supported() {
            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    log::info!("Using IoT API to set {device} brightness");
                    iot.set_brightness(&info.entry, percent).await?;
                    return Ok(());
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} brightness");
                client.set_brightness(info, percent).await?;
                return Ok(());
            }
        }
        anyhow::bail!("Unable to control brightness for {device}");
    }

    pub async fn device_set_color_temperature(
        self: &Arc<Self>,
        device: &Device,
        kelvin: u32,
    ) -> anyhow::Result<()> {
        if let Some(lan_dev) = &device.lan_device {
            log::info!("Using LAN API to set {device} color temperature");
            lan_dev.send_color_temperature_kelvin(kelvin).await?;
            // Clear before polling: poll_lan_api emits the state notification, so the
            // scene must already be cleared or HA briefly sees the new color + old scene.
            self.device_mut(&device.sku, &device.id)
                .await
                .set_active_scene(None);
            let sent = Instant::now();
            self.poll_lan_api(lan_dev, |status| {
                reads_back(status.color_temperature_kelvin, kelvin, 100, sent.elapsed())
            })
            .await?;
            return Ok(());
        }

        if device.iot_api_supported() {
            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    log::info!("Using IoT API to set {device} color temperature");
                    iot.set_color_temperature(&info.entry, kelvin).await?;
                    self.device_mut(&device.sku, &device.id)
                        .await
                        .set_active_scene(None);
                    return Ok(());
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} color temperature");
                client.set_color_temperature(info, kelvin).await?;
                self.device_mut(&device.sku, &device.id)
                    .await
                    .set_active_scene(None);
                return Ok(());
            }
        }
        anyhow::bail!("Unable to control color temperature for {device}");
    }

    /// Turn one light element (main/halo on H1270, or ambient/wall-wash/desk
    /// zones on H2800) on or off.
    ///
    /// The Platform API exposes `mainLightToggle` and `backgroundLightToggle`,
    /// but at least on the H1270 those report success without changing
    /// anything. Therefore only SKUs with a verified LAN/Platform toggle quirk
    /// (such as H2800) skip a disconnected IoT client to fall back to the
    /// Platform API; other SKUs keep using `get_iot_client()` so an IoT outage
    /// surfaces as an error instead of a false Platform success.
    pub async fn device_set_element_toggle(
        self: &Arc<Self>,
        device: &Device,
        instance: &str,
        on: bool,
    ) -> anyhow::Result<()> {
        let element = match (device.supports_h2800_hardware_settings(), instance) {
            (true, "ambientLightToggle") => Some(0),
            (true, "wallWashingLightToggle") => Some(1),
            (true, "deskLightToggle") => Some(2),
            (_, "mainLightToggle") => Some(0),
            (_, "backgroundLightToggle") => Some(1),
            _ => None,
        };

        if let Some(element) = element {
            // encode_for_sku only resolves a codec for SKUs the packet is
            // known to work on, so it doubles as the capability check
            if let Ok(command) =
                Base64HexBytes::encode_for_sku(&device.sku, &SetElementToggle { element, on })
            {
                if device.supports_lan_element_toggle() {
                    if let Some(lan_dev) = &device.lan_device {
                        log::info!("Using LAN API to set {device} {instance} to {on}");
                        lan_dev.send_real(command.base64()).await?;
                        self.device_mut(&device.sku, &device.id)
                            .await
                            .set_h2800_zone_toggle(instance, on);
                        return Ok(());
                    }
                }

                let iot = if device.supports_lan_element_toggle() {
                    self.iot_for_command(device).await
                } else {
                    self.get_iot_client().await
                };
                if let Some(iot) = iot {
                    if let Some(info) = &device.undoc_device_info {
                        if iot.is_device_compatible(&info.entry) {
                            log::info!("Using IoT API to set {device} {instance} to {on}");
                            iot.send_real(&info.entry, command.base64()).await?;
                            self.device_mut(&device.sku, &device.id)
                                .await
                                .set_h2800_zone_toggle(instance, on);
                            return Ok(());
                        }
                    }
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} {instance} to {on}");
                client.set_toggle_state(info, instance, on).await?;
                self.device_mut(&device.sku, &device.id)
                    .await
                    .clear_h2800_zone_toggle(instance);
                return Ok(());
            }
        }

        anyhow::bail!("Unable to set {instance} for {device}");
    }

    /// Turn gradient blending (`gradientToggle`) on or off.
    ///
    /// When a `SetGradientToggle` codec is registered for `device.sku` (e.g.
    /// H2800 `33 a3 <on>`), prefer LAN `ptReal` (when the SKU quirk enables
    /// LAN element toggles), then AWS IoT `ptReal`, before falling back to the
    /// Platform API.
    pub async fn device_set_gradient_toggle(
        self: &Arc<Self>,
        device: &Device,
        on: bool,
    ) -> anyhow::Result<()> {
        if let Ok(command) =
            Base64HexBytes::encode_for_sku(&device.sku, &crate::ble::SetGradientToggle { on })
        {
            if device.supports_lan_element_toggle() {
                if let Some(lan_dev) = &device.lan_device {
                    log::info!("Using LAN API to set {device} gradientToggle to {on}");
                    lan_dev.send_real(command.base64()).await?;
                    self.device_mut(&device.sku, &device.id)
                        .await
                        .set_gradient_state(on);
                    return Ok(());
                }
            }

            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    if iot.is_device_compatible(&info.entry) {
                        log::info!("Using IoT API to set {device} gradientToggle to {on}");
                        iot.send_real(&info.entry, command.base64()).await?;
                        self.device_mut(&device.sku, &device.id)
                            .await
                            .set_gradient_state(on);
                        return Ok(());
                    }
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} gradientToggle to {on}");
                client.set_toggle_state(info, "gradientToggle", on).await?;
                self.device_mut(&device.sku, &device.id)
                    .await
                    .clear_gradient_state();
                return Ok(());
            }
        }

        anyhow::bail!("Unable to set gradientToggle for {device}");
    }

    async fn send_pt_real_lan_or_iot(
        self: &Arc<Self>,
        device: &Device,
        commands: Vec<String>,
        label: &str,
    ) -> anyhow::Result<()> {
        if device.supports_h2800_hardware_settings() {
            if let Some(lan_dev) = &device.lan_device {
                log::info!("Using LAN API to {label} for {device}");
                lan_dev.send_real(commands).await?;
                return Ok(());
            }
        }

        if let Some((iot, entry)) = self.iot_device(device).await {
            log::info!("Using IoT API to {label} for {device}");
            iot.send_real(entry, commands).await?;
            return Ok(());
        }

        anyhow::bail!("Unable to {label} for {device}: no LAN or IoT path available");
    }

    pub async fn device_set_h2800_power_memory(
        self: &Arc<Self>,
        device: &Device,
        mode: u8,
    ) -> anyhow::Result<()> {
        anyhow::ensure!(
            mode <= 2,
            "H2800 power-off memory mode must be 0..=2, got {mode}"
        );
        let command =
            Base64HexBytes::encode_for_sku(&device.sku, &crate::ble::SetH2800PowerMemory { mode })?;
        self.send_pt_real_lan_or_iot(
            device,
            command.base64(),
            &format!("set power-off memory to {mode}"),
        )
        .await?;
        self.device_mut(&device.sku, &device.id)
            .await
            .set_h2800_power_memory(mode);
        Ok(())
    }

    pub async fn device_set_h2800_brightness_pref(
        self: &Arc<Self>,
        device: &Device,
        pref: u8,
    ) -> anyhow::Result<()> {
        let clamped = pref.clamp(1, 100);
        let previous_brightness = device.device_state().map(|s| s.brightness);
        let command = Base64HexBytes::encode_for_sku(
            &device.sku,
            &crate::ble::SetH2800BrightnessPref { pref: clamped },
        )?;
        self.send_pt_real_lan_or_iot(
            device,
            command.base64(),
            &format!("set ambient brightness preference to {clamped}"),
        )
        .await?;
        self.device_mut(&device.sku, &device.id)
            .await
            .set_h2800_brightness_pref(clamped);
        self.schedule_h2800_recalibration_refresh(device.id.clone(), previous_brightness);
        Ok(())
    }

    pub async fn device_trigger_h2800_onetap_adjust(
        self: &Arc<Self>,
        device: &Device,
    ) -> anyhow::Result<()> {
        let previous_brightness = device.device_state().map(|s| s.brightness);
        let command =
            Base64HexBytes::encode_for_sku(&device.sku, &crate::ble::TriggerH2800OneTapAdjust {})?;
        self.send_pt_real_lan_or_iot(device, command.base64(), "trigger one-tap adjust")
            .await?;
        self.schedule_h2800_recalibration_refresh(device.id.clone(), previous_brightness);
        Ok(())
    }

    /// Schedule a non-blocking status refresh after an H2800 ambient-sensor
    /// recalibration (`One-Tap Adjust` or `Ambient Brightness Preference`).
    /// The lightbar fades down, samples ambient light, and fades to the new
    /// brightness over ~2–3 seconds, so querying immediately would read the
    /// stale value.
    fn schedule_h2800_recalibration_refresh(
        self: &Arc<Self>,
        device_id: String,
        previous_brightness: Option<u8>,
    ) {
        let state = Arc::clone(self);
        tokio::spawn(async move {
            sleep(Duration::from_millis(3000)).await;
            let Some(device) = state.device_by_id(&device_id).await else {
                return;
            };
            match state
                .refresh_h2800_status_after_recalibration(&device, previous_brightness)
                .await
            {
                Ok(true) => {}
                Ok(false) => {
                    // Brightness unchanged on LAN (calibration fade may still
                    // be settling); re-check once more before giving up.
                    sleep(Duration::from_millis(1500)).await;
                    if let Some(device) = state.device_by_id(&device_id).await {
                        if let Err(err) = state
                            .refresh_h2800_status_after_recalibration(&device, None)
                            .await
                        {
                            log::debug!(
                                "Delayed H2800 recalibration status refresh failed for {device}: {err:#}"
                            );
                        }
                    }
                }
                Err(err) => {
                    log::debug!("H2800 recalibration status refresh failed for {device}: {err:#}");
                }
            }
        });
    }

    /// Query the latest brightness/power state after an H2800 ambient
    /// recalibration. Returns `Ok(true)` when refreshed (or no retry is needed)
    /// and `Ok(false)` when a LAN query returned the exact `previous_brightness`
    /// and a single follow-up check should be attempted.
    async fn refresh_h2800_status_after_recalibration(
        self: &Arc<Self>,
        device: &Device,
        previous_brightness: Option<u8>,
    ) -> anyhow::Result<bool> {
        if let (Some(lan_dev), Some(client)) = (&device.lan_device, self.get_lan_client().await) {
            let status = client.query_status(lan_dev).await?;
            let settled = previous_brightness.is_none_or(|prev| status.brightness != prev);
            self.device_mut(&lan_dev.sku, &lan_dev.device)
                .await
                .set_lan_device_status(status);
            self.notify_of_state_change(&lan_dev.device).await?;
            return Ok(settled);
        }

        if let Some((iot, entry)) = self.iot_device(device).await {
            iot.request_status_update(entry)
                .await
                .context("iot.request_status_update(h2800 recalibration)")?;
        }

        Ok(true)
    }

    pub async fn device_set_h2800_button_indicator(
        self: &Arc<Self>,
        device: &Device,
        on: bool,
    ) -> anyhow::Result<()> {
        let command = Base64HexBytes::encode_for_sku(
            &device.sku,
            &crate::ble::SetH2800ButtonIndicator { on },
        )?;
        self.send_pt_real_lan_or_iot(
            device,
            command.base64(),
            &format!("set button indicator to {on}"),
        )
        .await?;
        self.device_mut(&device.sku, &device.id)
            .await
            .set_h2800_button_indicator(on);
        Ok(())
    }

    async fn wait_for_h2800_radar_readback(
        &self,
        device_id: &str,
        before_seq: u64,
        timeout: Duration,
    ) -> Option<crate::ble::H2800RadarConfig> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(d) = self.device_by_id(device_id).await {
                if d.h2800_radar_config_read_seq != before_seq {
                    return d.h2800_radar_config;
                }
            }
            if Instant::now() >= deadline {
                return None;
            }
            sleep(Duration::from_millis(50)).await;
        }
    }

    /// Ask AWS IoT for a fresh `aa 47 01` readback and wait briefly for it
    /// to arrive, narrowing the window where an out-of-band Govee app
    /// schedule edit could be overwritten by a Home Assistant write.
    async fn refresh_h2800_radar_config_via_iot(
        self: &Arc<Self>,
        device: &Device,
        timeout: Duration,
    ) -> Option<crate::ble::H2800RadarConfig> {
        let (iot, entry) = self.iot_device(device).await?;
        let before_seq = self
            .device_by_id(&device.id)
            .await
            .map(|d| d.h2800_radar_config_read_seq)
            .unwrap_or(device.h2800_radar_config_read_seq);
        if let Err(err) = iot
            .send_real(entry, crate::ble::query_h2800_radar_config().base64())
            .await
        {
            log::debug!("Failed to query fresh H2800 radar config for {device}: {err:#}");
            return None;
        }
        self.wait_for_h2800_radar_readback(&device.id, before_seq, timeout)
            .await
    }

    async fn device_update_h2800_radar_config<F: FnOnce(&mut crate::ble::H2800RadarConfig)>(
        self: &Arc<Self>,
        device: &Device,
        label: &str,
        sets_enabled: bool,
        apply: F,
    ) -> anyhow::Result<()> {
        let existing = self
            .device_by_id(&device.id)
            .await
            .and_then(|d| d.h2800_radar_config)
            .or(device.h2800_radar_config);

        let iot_configured = device
            .undoc_device_info
            .as_ref()
            .is_some_and(|info| info.entry.device_topic().is_ok());

        // When AWS IoT is connected, request a fresh `aa 47 01` readback first
        // so recent Govee app schedule changes (or an unread startup config)
        // are picked up before we send the full struct.
        let fresh = if iot_configured {
            self.refresh_h2800_radar_config_via_iot(device, Duration::from_secs(2))
                .await
        } else {
            None
        };

        let mut cfg = match fresh.or(existing) {
            Some(cfg) => {
                if fresh.is_none() && self.iot_device(device).await.is_some() {
                    log::debug!(
                        "Fresh H2800 radar readback timed out for {device}; using cached config"
                    );
                }
                cfg
            }
            None => {
                // When the device belongs to a Govee account with an IoT topic
                // (including offline startups that loaded the cached device
                // list before `start_iot_client` ran), refuse to write a
                // fabricated default schedule before `aa 47 01` has been read.
                if iot_configured {
                    if self.iot_device(device).await.is_some() {
                        anyhow::bail!(
                            "H2800 motion settings have not been read from {device} yet; \
                             requested current settings over IoT — retry shortly to avoid \
                             overwriting your schedule"
                        );
                    }
                    anyhow::bail!(
                        "H2800 motion settings have not been read from {device} yet and \
                         AWS IoT is not connected; refusing to overwrite your schedule \
                         with defaults"
                    );
                }
                // Without AWS IoT there is no readback path. Only the Motion
                // Mode switch explicitly states `enabled`; distance and timeout
                // edits must refuse until Motion Mode has been set so they
                // cannot silently turn radar sensing off via `default_schedule()`.
                anyhow::ensure!(
                    sets_enabled,
                    "H2800 motion settings of {device} are unknown without AWS IoT; \
                     switch Motion Mode on or off first"
                );
                log::warn!(
                    "H2800 motion settings for {device} have not been read (AWS IoT unavailable); \
                     applying default 24/7 schedule"
                );
                crate::ble::H2800RadarConfig::default_schedule()
            }
        };
        apply(&mut cfg);
        cfg.delay_seconds = cfg.delay_seconds.clamp(
            crate::ble::H2800RadarConfig::MIN_DELAY_SECONDS,
            crate::ble::H2800RadarConfig::MAX_DELAY_SECONDS,
        );

        let command =
            Base64HexBytes::encode_for_sku(&device.sku, &crate::ble::SetH2800RadarConfig(cfg))?;
        self.send_pt_real_lan_or_iot(device, command.base64(), label)
            .await?;
        self.device_mut(&device.sku, &device.id)
            .await
            .set_h2800_radar_config(cfg);
        Ok(())
    }

    pub async fn device_set_h2800_motion_mode(
        self: &Arc<Self>,
        device: &Device,
        on: bool,
    ) -> anyhow::Result<()> {
        self.device_update_h2800_radar_config(
            device,
            &format!("set motion mode to {on}"),
            true,
            |cfg| cfg.enabled = on,
        )
        .await
    }

    pub async fn device_set_h2800_motion_distance(
        self: &Arc<Self>,
        device: &Device,
        distance_code: u8,
    ) -> anyhow::Result<()> {
        anyhow::ensure!(
            matches!(
                distance_code,
                crate::ble::H2800RadarConfig::DISTANCE_80CM
                    | crate::ble::H2800RadarConfig::DISTANCE_150CM
            ),
            "H2800 motion distance code must be 2 (80cm) or 3 (1.5m), got {distance_code}"
        );
        self.device_update_h2800_radar_config(
            device,
            &format!("set motion distance code to {distance_code}"),
            false,
            |cfg| cfg.distance_code = distance_code,
        )
        .await
    }

    pub async fn device_set_h2800_motion_timeout(
        self: &Arc<Self>,
        device: &Device,
        delay_seconds: u16,
    ) -> anyhow::Result<()> {
        let clamped = delay_seconds.clamp(
            crate::ble::H2800RadarConfig::MIN_DELAY_SECONDS,
            crate::ble::H2800RadarConfig::MAX_DELAY_SECONDS,
        );
        self.device_update_h2800_radar_config(
            device,
            &format!("set motion timeout to {clamped}s"),
            false,
            |cfg| cfg.delay_seconds = clamped,
        )
        .await
    }

    // FIXME: this function probably shouldn't exist here
    async fn try_humidifier_set_nightlight<F: Fn(&mut SetHumidifierNightlightParams)>(
        self: &Arc<Self>,
        device: &Device,
        apply: F,
    ) -> anyhow::Result<bool> {
        let mut params: SetHumidifierNightlightParams =
            device.nightlight_state.unwrap_or_default().into();
        (apply)(&mut params);

        if let Ok(command) = Base64HexBytes::encode_for_sku(&device.sku, &params) {
            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    log::info!("Using IoT API to set {device} color");
                    iot.send_real(&info.entry, command.base64()).await?;
                    return Ok(true);
                }
            }
        }

        Ok(false)
    }

    pub async fn humidifier_set_parameter(
        self: &Arc<Self>,
        device: &Device,
        work_mode: i64,
        value: i64,
    ) -> anyhow::Result<()> {
        if let Ok(command) = Base64HexBytes::encode_for_sku(
            &device.sku,
            &SetHumidifierMode {
                mode: work_mode as u8,
                param: value as u8,
            },
        ) {
            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    iot.send_real(&info.entry, command.base64()).await?;
                    return Ok(());
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                client.set_work_mode(info, work_mode, value).await?;
                return Ok(());
            }
        }
        anyhow::bail!("Unable to control humidifier parameter work_mode={work_mode} for {device}");
    }

    pub async fn device_set_color_rgb(
        self: &Arc<Self>,
        device: &Device,
        r: u8,
        g: u8,
        b: u8,
    ) -> anyhow::Result<()> {
        if self
            .try_humidifier_set_nightlight(device, |p| {
                p.r = r;
                p.g = g;
                p.b = b;
                p.on = true;
            })
            .await?
        {
            return Ok(());
        }

        if let Some(lan_dev) = &device.lan_device {
            let color = crate::lan_api::DeviceColor { r, g, b };
            log::info!("Using LAN API to set {device} color");
            lan_dev.send_color_rgb(color).await?;
            // Clear before polling: poll_lan_api emits the state notification, so the
            // scene must already be cleared or HA briefly sees the new color + old scene.
            self.device_mut(&device.sku, &device.id)
                .await
                .set_active_scene(None);
            self.poll_lan_api(lan_dev, |status| status.color == color)
                .await?;
            return Ok(());
        }

        if device.iot_api_supported() {
            if let Some(iot) = self.iot_for_command(device).await {
                if let Some(info) = &device.undoc_device_info {
                    log::info!("Using IoT API to set {device} color");
                    iot.set_color_rgb(&info.entry, r, g, b).await?;
                    self.device_mut(&device.sku, &device.id)
                        .await
                        .set_active_scene(None);
                    return Ok(());
                }
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} color");
                client.set_color_rgb(info, r, g, b).await?;
                self.device_mut(&device.sku, &device.id)
                    .await
                    .set_active_scene(None);
                return Ok(());
            }
        }
        anyhow::bail!("Unable to control color for {device}");
    }

    pub async fn device_set_segment_rgb(
        self: &Arc<Self>,
        device: &Device,
        segment: u32,
        r: u8,
        g: u8,
        b: u8,
    ) -> anyhow::Result<()> {
        if let Some(lan_dev) = &device.lan_device {
            if let (Some(protocol), true) = (
                device.local_segment_protocol(),
                crate::ble::segment_fits_local_bitmask(segment),
            ) {
                let color = crate::lan_api::DeviceColor { r, g, b };
                log::info!("Using LAN API to set {device} segment {segment} color");
                lan_dev
                    .send_segment_rgb_with_protocol(protocol, segment, color)
                    .await?;
                return Ok(());
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} segment {segment} color");
                client.set_segment_rgb(info, segment, r, g, b).await?;
                return Ok(());
            }
        }

        anyhow::bail!("Unable to control segment {segment} color for {device}");
    }

    pub async fn device_set_segment_brightness(
        self: &Arc<Self>,
        device: &Device,
        segment: u32,
        percent: u8,
    ) -> anyhow::Result<()> {
        if let Some(lan_dev) = &device.lan_device {
            if let (Some(protocol), true) = (
                device.local_segment_protocol(),
                crate::ble::segment_fits_local_bitmask(segment),
            ) {
                if percent == 0 {
                    // On H6061 and H2800, brightness=0 leaves a dim glow; rgb=(0,0,0) turns the segment off.
                    log::info!("Using LAN API to turn {device} segment {segment} off");
                    lan_dev
                        .send_segment_rgb_with_protocol(
                            protocol,
                            segment,
                            crate::lan_api::DeviceColor { r: 0, g: 0, b: 0 },
                        )
                        .await?;
                } else {
                    log::info!(
                        "Using LAN API to set {device} segment {segment} brightness to {percent}%"
                    );
                    lan_dev.send_segment_brightness(segment, percent).await?;
                }
                return Ok(());
            }
        }

        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} segment {segment} brightness");
                client
                    .set_segment_brightness(info, segment, percent)
                    .await?;
                return Ok(());
            }
        }

        anyhow::bail!("Unable to control segment {segment} brightness for {device}");
    }

    pub async fn poll_after_control(self: &Arc<Self>, id: String) {
        let Some(device) = self.device_by_id(&id).await else {
            return;
        };

        let iot_available = self
            .get_iot_client()
            .await
            .is_some_and(|iot| iot.is_connected());

        if device.pollable_via_iot() && iot_available {
            return;
        }
        if device.pollable_via_lan() {
            return;
        }

        // Add a slight delay, as the status returned
        // by the platform API isn't guaranteed to be
        // coherent with the command we just issued
        // right away :-/
        sleep(Duration::from_secs(5)).await;

        log::info!("Polling {device} to get latest state after control");
        if let Err(err) = self.poll_platform_api(&device).await {
            log::error!("Polling {device} failed: {err:#}");
        }
    }

    pub async fn device_list_scenes(&self, device: &Device) -> anyhow::Result<Vec<String>> {
        // TODO: some plumbing to maintain offline scene controls for preferred-LAN control
        // Flatten the cached categorized catalog to a flat name list so this path shares
        // the same `scene_catalog_cache` as `device_list_scenes_categorized()` rather than
        // hitting the Govee API on every call.
        let catalog = self.device_list_scenes_categorized(device).await?;
        let names = catalog
            .into_iter()
            .flat_map(|cat| cat.scenes.into_iter().map(|scene| scene.name))
            .collect();
        Ok(sort_and_dedup_scenes(names))
    }

    /// Clears every device's in-memory scene-catalog cache. The MQTT cache-purge
    /// button only recreates the on-disk cache; without this, a stale scene catalog
    /// would survive a purge and only clear on a full restart.
    pub async fn clear_scene_catalogs(&self) {
        for device in self.devices_by_id.lock().await.values_mut() {
            device.clear_scene_catalog();
        }
    }

    /// Returns the scene catalog with category structure preserved.
    /// Unlike `device_list_scenes()` which returns a flat `Vec<String>`,
    /// this preserves category groupings and icon URLs from the Govee API.
    /// Results are cached in the Device struct after first fetch.
    pub async fn device_list_scenes_categorized(
        &self,
        device: &Device,
    ) -> anyhow::Result<Vec<SceneCatalogCategory>> {
        let device = self
            .device_by_id(&device.id)
            .await
            .unwrap_or_else(|| device.clone());
        let mut cached = device.scene_catalog_cache().cloned();
        if let Some(cached) = &mut cached {
            retain_executable_scenes(&mut cached.categories);
        }

        if let Some(cached) = &cached {
            if !self.should_refresh_scene_catalog(&device, cached).await {
                return Ok(cached.categories.clone());
            }
        }

        let mut catalog = match self.fetch_scene_catalog(&device).await {
            Ok(catalog) => catalog,
            Err(err) => {
                if let Some(cached) = cached {
                    log::warn!(
                        "Scene catalog refresh failed for {device}: {err:#}; using cached catalog"
                    );
                    return Ok(cached.categories);
                }
                return Err(err);
            }
        };
        // Normalize before testing emptiness so an empty-only upstream catalog
        // uses the same cached fallback and recovery rules as an empty response.
        retain_executable_scenes(&mut catalog.categories);

        // On refresh, keep the cached scenes if the fresh fetch came back empty (e.g. a
        // transient upstream failure) rather than serving an empty list. The fresh
        // `platform_signature` is still adopted below so the refresh check settles
        // instead of refetching on every state notification. (The platform-vs-undoc
        // source tradeoff is handled inside `fetch_scene_catalog`, which uses the
        // platform names as the authoritative spine and enriches them with undoc
        // icons/hints — so a refresh never drops controllable scenes or their media.)
        if let Some(cached) = &cached {
            if catalog.categories.is_empty() && !cached.categories.is_empty() {
                catalog.categories = cached.categories.clone();
            }
        }

        // Cache the (possibly preserved) catalog so the platform-signature refresh
        // check stabilizes. A still-empty result is left uncached so a device whose
        // metadata hasn't loaded yet isn't pinned to "no scenes".
        if !catalog.categories.is_empty() {
            self.device_mut(&device.sku, &device.id)
                .await
                .set_scene_catalog(catalog.clone());
        }

        Ok(catalog.categories)
    }

    /// Fetches the scene catalog from the Govee API (no caching).
    async fn fetch_scene_catalog(&self, device: &Device) -> anyhow::Result<SceneCatalogCache> {
        let platform_client = self.get_platform_client().await;
        let platform_signature = platform_client
            .as_ref()
            .and_then(|_| scene_platform_signature(device));

        // Platform API is the authoritative set of controllable scene names but carries
        // no icons/hints. When it returns names, use them as the spine and enrich each
        // with icon/hint metadata from the undocumented API, matched by name. Scenes with
        // no undoc match still appear (without a thumbnail); undoc-only scenes the platform
        // can't drive are intentionally dropped. This is strictly >= using either source
        // alone: it never hides a controllable scene and never loses a thumbnail that exists.
        if let Some(client) = platform_client {
            if let Some(info) = &device.http_device_info {
                let names = sort_and_dedup_scenes(client.list_scene_names(info).await?);
                if !names.is_empty() {
                    let media = scene_media_by_name(&device.sku).await;
                    return Ok(SceneCatalogCache {
                        platform_signature,
                        categories: vec![SceneCatalogCategory {
                            name: "All".to_string(),
                            scenes: enrich_scene_names(names, &media),
                        }],
                    });
                }
            }
        }

        // No platform names available — fall back to the undocumented catalog wholesale
        // (preserves its real category groupings, icons, and hints).
        if let Ok(categories) = GoveeUndocumentedApi::get_scenes_for_device(&device.sku).await {
            let mut result = vec![];
            for cat in categories {
                let mut scenes = vec![];
                for scene in cat.scenes {
                    // Same validity filter as device_list_scenes():
                    // include only if at least one LightEffectEntry has scene_code != 0
                    let valid = scene
                        .light_effects
                        .iter()
                        .any(|effect| effect.scene_code != 0);
                    if valid {
                        scenes.push(SceneCatalogEntry {
                            name: scene.scene_name,
                            icon_urls: scene.icon_urls,
                            hint: if scene.scenes_hint.is_empty() {
                                None
                            } else {
                                Some(scene.scenes_hint)
                            },
                        });
                    }
                }
                if !scenes.is_empty() {
                    result.push(SceneCatalogCategory {
                        name: cat.category_name,
                        scenes,
                    });
                }
            }
            return Ok(SceneCatalogCache {
                platform_signature,
                categories: result,
            });
        }

        Ok(SceneCatalogCache {
            platform_signature,
            categories: vec![],
        })
    }

    async fn should_refresh_scene_catalog(
        &self,
        device: &Device,
        cache: &SceneCatalogCache,
    ) -> bool {
        if self.get_platform_client().await.is_none() {
            return false;
        }

        let current_signature = scene_platform_signature(device);
        current_signature.is_some() && cache.platform_signature != current_signature
    }

    pub async fn device_set_target_temperature(
        self: &Arc<Self>,
        device: &Device,
        instance_name: &str,
        target: TemperatureValue,
    ) -> anyhow::Result<()> {
        if let Some(client) = self.get_platform_client().await {
            if let Some(info) = &device.http_device_info {
                log::info!("Using Platform API to set {device} target temperature to {target}");
                client
                    .set_target_temperature(info, instance_name, target, device.auto_stop)
                    .await?;
                return Ok(());
            }
        }

        anyhow::bail!("Unable to set temperature for {device}");
    }

    pub async fn device_set_scene(
        self: &Arc<Self>,
        device: &Device,
        scene: &str,
    ) -> anyhow::Result<()> {
        self.device_set_scene_with_music_color(device, scene, None)
            .await
    }

    /// Set a scene, optionally carrying the Platform API's single music-mode
    /// colour. The colour only has meaning for `Music:` effects; other scene
    /// and LAN paths retain their existing behaviour.
    pub async fn device_set_scene_with_music_color(
        self: &Arc<Self>,
        device: &Device,
        scene: &str,
        music_color: Option<DeviceColor>,
    ) -> anyhow::Result<()> {
        // TODO: some plumbing to maintain offline scene controls for preferred-LAN control
        let avoid_platform_api = device.avoid_platform_api();

        if !avoid_platform_api {
            if let Some(client) = self.get_platform_client().await {
                if let Some(info) = &device.http_device_info {
                    log::info!("Using Platform API to set {device} to scene {scene}");
                    let settings = if scene.strip_prefix("Music: ").is_some() {
                        // Music styles carry the stored sensitivity preference:
                        // it cannot be sent on its own, so it rides the style
                        // change. Read it fresh rather than from `device`:
                        // callers hold a snapshot cloned before they acquire the
                        // per-device permit, so a queued slider write would
                        // otherwise be lost.
                        let sensitivity = self
                            .device_music_sensitivity(&device.id)
                            .await
                            .unwrap_or_else(|| device.music_sensitivity());
                        let rgb = music_color.map(|color| {
                            ((color.r as u32) << 16) | ((color.g as u32) << 8) | color.b as u32
                        });
                        MusicModeSettings { sensitivity, rgb }
                    } else {
                        // Ordinary scenes ignore music-only settings and avoid
                        // touching the canonical device map on this hot path.
                        MusicModeSettings::default()
                    };
                    client
                        .set_scene_by_name_with_music_settings(info, scene, settings)
                        .await?;
                    self.device_mut(&device.sku, &device.id)
                        .await
                        .set_active_scene(Some(scene));
                    return Ok(());
                }
            }
        }

        if let Some(lan_dev) = &device.lan_device {
            log::info!("Using LAN API to set {device} to scene {scene}");
            lan_dev.set_scene_by_name(scene).await?;

            self.device_mut(&device.sku, &device.id)
                .await
                .set_active_scene(Some(scene));
            return Ok(());
        }

        anyhow::bail!("Unable to set scene for {device}");
    }

    /// Program music mode with a caller-chosen palette. LAN-only: the
    /// frames ride `ptReal`, and no other transport is verified for them
    /// (docs/MUSIC_MODE.md). The burst is UDP without acknowledgement, so
    /// it is sent twice, like the Govee app does — the sequence is
    /// idempotent, and a lost burst otherwise means a silently ignored
    /// command.
    pub async fn device_set_music_palette(
        self: &Arc<Self>,
        device: &Device,
        encoded: Vec<String>,
    ) -> anyhow::Result<()> {
        if let Some(lan_dev) = &device.lan_device {
            log::info!("Using LAN API to set {device} music palette");
            lan_dev.send_real(encoded.clone()).await?;
            sleep(Duration::from_millis(300)).await;
            lan_dev.send_real(encoded).await?;
            // The device no longer shows whatever scene the bridge last
            // applied; music mode replaces it.
            self.device_mut(&device.sku, &device.id)
                .await
                .set_active_scene(None);
            return Ok(());
        }

        anyhow::bail!(
            "Unable to set music palette for {device}: it was not discovered \
             on the LAN. Music palettes are LAN-only; check that LAN Control \
             is enabled for this device in the Govee Home app"
        );
    }

    // Take care not to call this while you hold a mutable device
    // reference, as that will deadlock!
    pub async fn notify_of_state_change(self: &Arc<Self>, device_id: &str) -> anyhow::Result<()> {
        let Some(canonical_device) = self.device_by_id(device_id).await else {
            anyhow::bail!("Device not found: {device_id}");
        };

        if let Some(hass) = self.get_hass_client().await {
            hass.advise_hass_of_light_state(&canonical_device, self)
                .await?;
        }

        Ok(())
    }
}

/// How long to hold out for the exact value before a near one will do
const EXACT_READ_BACK: Duration = Duration::from_secs(1);

/// Whether a value read back from a device confirms the one that was sent.
/// Some lamps report brightness or color temperature slightly rounded, and
/// insisting on equality holds up the next command until the wait times out.
/// A near value is not taken at once, because it may be the old one.
fn reads_back(actual: u32, wanted: u32, tolerance: u32, waited: Duration) -> bool {
    actual == wanted || (waited >= EXACT_READ_BACK && actual.abs_diff(wanted) <= tolerance)
}

fn retain_executable_scenes(categories: &mut Vec<SceneCatalogCategory>) {
    for category in categories.iter_mut() {
        category.scenes.retain(|scene| !scene.name.is_empty());
    }
    categories.retain(|category| !category.scenes.is_empty());
}

pub fn sort_and_dedup_scenes(mut scenes: Vec<String>) -> Vec<String> {
    scenes.sort_by_key(|s| s.to_ascii_lowercase());
    scenes.dedup();
    scenes
}

fn scene_platform_signature(device: &Device) -> Option<String> {
    let info = device.http_device_info.as_ref()?;
    let mut capabilities: Vec<_> = info
        .capabilities
        .iter()
        .map(|cap| format!("{:?}:{}", cap.kind, cap.instance))
        .collect();
    capabilities.sort();
    Some(format!(
        "{}:{}:{}",
        info.sku,
        info.device,
        capabilities.join("|")
    ))
}

/// Best-effort map of scene name (lowercased) -> (icon_urls, hint) from the
/// undocumented API, used to enrich the authoritative platform scene list. Returns
/// an empty map when the undocumented API is unavailable, so enrichment degrades to
/// platform-names-only rather than failing. The first occurrence of a name wins.
async fn scene_media_by_name(sku: &str) -> HashMap<String, (Vec<String>, Option<String>)> {
    let mut media = HashMap::new();
    if let Ok(categories) = GoveeUndocumentedApi::get_scenes_for_device(sku).await {
        for cat in categories {
            for scene in cat.scenes {
                let hint = if scene.scenes_hint.is_empty() {
                    None
                } else {
                    Some(scene.scenes_hint)
                };
                media
                    .entry(scene.scene_name.to_ascii_lowercase())
                    .or_insert((scene.icon_urls, hint));
            }
        }
    }
    media
}

/// Builds scene entries from the authoritative platform name list, attaching undoc
/// icon/hint metadata where the name matches (case-insensitively). Every platform
/// name yields exactly one entry; a name with no media match still appears with empty
/// media. Undoc-only names (not in `names`) are not represented — the platform decides
/// the controllable set.
fn enrich_scene_names(
    names: Vec<String>,
    media: &HashMap<String, (Vec<String>, Option<String>)>,
) -> Vec<SceneCatalogEntry> {
    names
        .into_iter()
        .map(|name| {
            let (icon_urls, hint) = media
                .get(&name.to_ascii_lowercase())
                .cloned()
                .unwrap_or_default();
            SceneCatalogEntry {
                name,
                icon_urls,
                hint,
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::platform_api::test::SceneCatalogFixture;
    use crate::platform_api::{DeviceCapabilityKind, GoveeApiClient, HttpDeviceInfo};

    fn test_scene_catalog_cache(
        platform_signature: Option<String>,
        scene_name: &str,
    ) -> SceneCatalogCache {
        SceneCatalogCache {
            platform_signature,
            categories: vec![SceneCatalogCategory {
                name: "All".to_string(),
                scenes: vec![SceneCatalogEntry {
                    name: scene_name.to_string(),
                    icon_urls: vec![],
                    hint: None,
                }],
            }],
        }
    }

    fn dynamic_scene_capability(instance: &str) -> DeviceCapability {
        DeviceCapability {
            kind: DeviceCapabilityKind::DynamicScene,
            instance: instance.to_string(),
            parameters: None,
            alarm_type: None,
            event_state: None,
        }
    }

    fn http_device_info(id: &str, instance: &str) -> HttpDeviceInfo {
        HttpDeviceInfo {
            sku: "H6001".to_string(),
            device: id.to_string(),
            device_name: "Test Light".to_string(),
            device_type: DeviceType::Light,
            capabilities: vec![dynamic_scene_capability(instance)],
        }
    }

    #[test]
    fn test_scene_catalog_entry_hint_serde_round_trip() {
        // hint: Some should serialize with "hint" field present
        let entry_with_hint = SceneCatalogEntry {
            name: "Karst Cave".to_string(),
            icon_urls: vec!["https://example.com/icon.png".to_string()],
            hint: Some("Calm green tones".to_string()),
        };
        let json = serde_json::to_string(&entry_with_hint).unwrap();
        assert!(json.contains("\"hint\":\"Calm green tones\""));
        let deserialized: SceneCatalogEntry = serde_json::from_str(&json).unwrap();
        assert_eq!(deserialized.hint, Some("Calm green tones".to_string()));

        // hint: None should omit the "hint" field entirely (skip_serializing_if)
        let entry_no_hint = SceneCatalogEntry {
            name: "Sunset Glow".to_string(),
            icon_urls: vec![],
            hint: None,
        };
        let json = serde_json::to_string(&entry_no_hint).unwrap();
        assert!(!json.contains("hint"));
        // Deserializing JSON without "hint" field should produce None (serde default)
        let deserialized: SceneCatalogEntry = serde_json::from_str(&json).unwrap();
        assert_eq!(deserialized.hint, None);
    }

    #[test]
    fn test_enrich_scene_names_uses_platform_spine_with_undoc_media() {
        // Platform is the authoritative controllable set; undoc supplies icons/hints.
        let mut media = HashMap::new();
        media.insert(
            "aurora".to_string(),
            (
                vec!["https://example.com/aurora.png".to_string()],
                Some("calm".to_string()),
            ),
        );
        // Undoc has a scene the platform does NOT list — it must be dropped.
        media.insert(
            "undoc only".to_string(),
            (vec!["https://example.com/x.png".to_string()], None),
        );

        // Platform lists "Aurora" (matches, case-insensitively via "AURORA") and
        // "Music: Energic" (platform-only, no undoc media).
        let names = vec!["AURORA".to_string(), "Music: Energic".to_string()];
        let scenes = enrich_scene_names(names, &media);

        // Exactly the platform set, in platform order. Undoc-only scene not present.
        assert_eq!(scenes.len(), 2);
        assert_eq!(scenes[0].name, "AURORA");
        assert_eq!(
            scenes[0].icon_urls,
            vec!["https://example.com/aurora.png".to_string()]
        );
        assert_eq!(scenes[0].hint.as_deref(), Some("calm"));

        // Platform-only scene survives (controllable) but carries no thumbnail.
        assert_eq!(scenes[1].name, "Music: Energic");
        assert!(scenes[1].icon_urls.is_empty());
        assert_eq!(scenes[1].hint, None);

        assert!(!scenes
            .iter()
            .any(|s| s.name.eq_ignore_ascii_case("undoc only")));
    }

    #[test]
    fn test_scene_catalog_entry_hint_empty_string_convention() {
        // The convention: empty scenes_hint from API becomes None, non-empty becomes Some.
        // This tests the pattern used in fetch_scene_catalog.
        let empty_hint = "";
        let result: Option<String> = if empty_hint.is_empty() {
            None
        } else {
            Some(empty_hint.to_string())
        };
        assert_eq!(result, None);

        let non_empty_hint = "Gentle pulsing warmth";
        let result: Option<String> = if non_empty_hint.is_empty() {
            None
        } else {
            Some(non_empty_hint.to_string())
        };
        assert_eq!(result, Some("Gentle pulsing warmth".to_string()));
    }

    #[test]
    fn test_sort_and_dedup_scenes() {
        let scenes = vec![
            "Sunset".to_string(),
            "aurora".to_string(),
            "Blaze".to_string(),
            "aurora".to_string(),
            "Sunset".to_string(),
        ];
        let result = sort_and_dedup_scenes(scenes);
        assert_eq!(result, vec!["aurora", "Blaze", "Sunset"]);
    }

    #[test]
    fn a_rounded_read_back_is_accepted_only_after_waiting() {
        let soon = Duration::from_millis(100);
        let later = EXACT_READ_BACK;
        assert!(reads_back(50, 50, 1, soon));
        assert!(!reads_back(49, 50, 1, soon));
        assert!(reads_back(49, 50, 1, later));
        assert!(!reads_back(48, 50, 1, later));
        assert!(reads_back(4000, 4100, 100, later));
        assert!(!reads_back(4000, 4101, 100, later));
    }

    #[test]
    fn test_sort_and_dedup_scenes_empty() {
        let result = sort_and_dedup_scenes(vec![]);
        assert!(result.is_empty());
    }

    #[test]
    fn test_sort_and_dedup_scenes_case_insensitive_order() {
        // Verify case-insensitive sorting keeps correct order
        let scenes = vec!["Zelda".to_string(), "alpha".to_string(), "Beta".to_string()];
        let result = sort_and_dedup_scenes(scenes);
        assert_eq!(result, vec!["alpha", "Beta", "Zelda"]);
    }

    #[test]
    fn test_scene_catalog_category_serde_round_trip() {
        let category = SceneCatalogCategory {
            name: "Nature".to_string(),
            scenes: vec![
                SceneCatalogEntry {
                    name: "Forest".to_string(),
                    icon_urls: vec!["https://example.com/forest.png".to_string()],
                    hint: Some("Deep greens".to_string()),
                },
                SceneCatalogEntry {
                    name: "Ocean".to_string(),
                    icon_urls: vec![],
                    hint: None,
                },
            ],
        };
        let json = serde_json::to_string(&category).unwrap();
        let deserialized: SceneCatalogCategory = serde_json::from_str(&json).unwrap();
        assert_eq!(deserialized.name, "Nature");
        assert_eq!(deserialized.scenes.len(), 2);
        assert_eq!(deserialized.scenes[0].hint, Some("Deep greens".to_string()));
        assert_eq!(deserialized.scenes[1].hint, None);
    }

    #[tokio::test]
    async fn commands_leave_a_disconnected_iot_client_for_the_platform_api() {
        use std::sync::atomic::Ordering;

        // Never dropped: destroying a mosquitto client hangs on Windows GNU
        // builds.
        let state = std::mem::ManuallyDrop::new(State::new());
        let client = mosquitto_rs::Client::with_id("g2m-fallback-test", true).unwrap();
        let (iot, connected) = IotClient::for_test(client);
        state.set_iot_client(iot).await;

        let mut device = Device::new("H6072", "AA:BB:CC:DD:EE:FF:11:22");
        device.http_device_info = Some(crate::platform_api::HttpDeviceInfo {
            sku: device.sku.clone(),
            device: device.id.clone(),
            device_name: "Test Light".to_string(),
            device_type: crate::platform_api::DeviceType::Light,
            capabilities: vec![],
        });

        connected.store(false, Ordering::Relaxed);
        assert!(
            state.iot_for_command(&device).await.is_some(),
            "with no other way to reach the device, IoT is still tried"
        );

        state
            .set_platform_client(crate::platform_api::GoveeApiClient::new("key"))
            .await;
        assert!(state.iot_for_command(&device).await.is_none());

        connected.store(true, Ordering::Relaxed);
        assert!(state.iot_for_command(&device).await.is_some());
    }

    #[tokio::test]
    async fn test_state_temperature_scale_default() {
        let state = State::new();
        let scale = state.get_temperature_scale().await;
        // Default should be Celsius
        assert!(matches!(scale, TemperatureScale::Celsius));
    }

    #[tokio::test]
    async fn test_state_temperature_scale_round_trip() {
        let state = State::new();
        state
            .set_temperature_scale(TemperatureScale::Fahrenheit)
            .await;
        let scale = state.get_temperature_scale().await;
        assert!(matches!(scale, TemperatureScale::Fahrenheit));
    }

    #[tokio::test]
    async fn test_state_hass_disco_prefix_default_empty() {
        let state = State::new();
        let prefix = state.get_hass_disco_prefix().await;
        assert_eq!(prefix, "");
    }

    #[tokio::test]
    async fn test_state_hass_disco_prefix_round_trip() {
        let state = State::new();
        state
            .set_hass_disco_prefix("homeassistant".to_string())
            .await;
        let prefix = state.get_hass_disco_prefix().await;
        assert_eq!(prefix, "homeassistant");
    }

    #[tokio::test]
    async fn test_state_device_mut_creates_device() {
        let state = State::new();
        {
            let _device = state.device_mut("H6001", "AA:BB:CC:DD:EE:FF").await;
        }
        let devices = state.devices().await;
        assert_eq!(devices.len(), 1);
    }

    #[tokio::test]
    async fn test_state_devices_empty_by_default() {
        let state = State::new();
        let devices = state.devices().await;
        assert!(devices.is_empty());
    }

    #[tokio::test]
    async fn local_device_updates_share_the_control_semaphore() {
        let state = State::new();
        let device = Device::new("H607C", "AA:BB:CC:DD:EE:FF");
        let first = state
            .acquire_device_update_permit(&device)
            .await
            .expect("first update permit");

        assert!(
            tokio::time::timeout(
                Duration::from_millis(20),
                state.acquire_device_update_permit(&device)
            )
            .await
            .is_err(),
            "a second update for the same device must wait"
        );

        drop(first);
        let _second = tokio::time::timeout(
            Duration::from_secs(1),
            state.acquire_device_update_permit(&device),
        )
        .await
        .expect("the next update must proceed after release")
        .expect("second update permit");
    }

    #[tokio::test]
    async fn test_scene_catalog_reads_canonical_cache_for_stale_clone() {
        let state = State::new();
        let stale_clone = Device::new("H6001", "AA:BB:CC:DD:EE:FF");
        {
            let mut canonical = state.device_mut("H6001", "AA:BB:CC:DD:EE:FF").await;
            canonical.set_scene_catalog(test_scene_catalog_cache(None, "Aurora"));
        }

        let catalog = state
            .device_list_scenes_categorized(&stale_clone)
            .await
            .unwrap();

        assert_eq!(catalog.len(), 1);
        assert_eq!(catalog[0].scenes[0].name, "Aurora");
    }

    fn mixed_scene_catalog() -> SceneCatalogCache {
        SceneCatalogCache {
            platform_signature: None,
            categories: serde_json::from_value(serde_json::json!([
                {"name": "Nature", "scenes": [
                    {"name": "", "icon_urls": [], "hint": "not executable"},
                    {"name": "None", "icon_urls": ["https://example.com/scene.png"],
                     "hint": "scene metadata"}
                ]},
                {"name": "Empty", "scenes": [{"name": "", "icon_urls": []}]},
                {"name": "Exact names", "scenes": [
                    {"name": " AURORA ", "icon_urls": ["https://example.com/scene.png"],
                     "hint": "scene metadata"}
                ]},
                {"name": "Already empty", "scenes": []}
            ]))
            .unwrap(),
        }
    }

    fn assert_executable_scene_catalog(catalog: &[SceneCatalogCategory]) {
        assert_eq!(
            serde_json::to_value(catalog).unwrap(),
            serde_json::json!([
                {"name": "Nature", "scenes": [
                    {"name": "None", "icon_urls": ["https://example.com/scene.png"],
                     "hint": "scene metadata"}
                ]},
                {"name": "Exact names", "scenes": [
                    {"name": " AURORA ", "icon_urls": ["https://example.com/scene.png"],
                     "hint": "scene metadata"}
                ]}
            ]),
            "remove empty entries/categories without losing names, order, grouping or media"
        );
    }

    fn undoc_scene(name: &str, code: u16) -> crate::undoc_api::LightEffectScene {
        serde_json::from_value(serde_json::json!({
            "sceneId": 1, "sceneName": name, "analyticName": "fixture",
            "iconUrls": ["https://example.com/scene.png"],
            "sceneType": 0, "sceneCode": 0, "scenceCategoryId": 1,
            "popUpPrompt": 0, "scenesHint": "scene metadata", "rule": null,
            "voiceUrl": "", "createTime": 0,
            "lightEffects": [{
                "scenceParamId": 1, "scenceName": name, "scenceParam": "",
                "sceneCode": code, "specialEffect": [], "cmdVersion": null,
                "sceneType": 0, "diyEffectCode": [], "diyEffectStr": "",
                "rules": [], "speedInfo": null
            }]
        }))
        .unwrap()
    }

    async fn state_with_scene_fixture(fixture: &SceneCatalogFixture) -> (State, Device) {
        let state = State::new();
        state.set_platform_client(fixture.client.clone()).await;
        let device = {
            let mut device = state
                .device_mut(&fixture.info.sku, &fixture.info.device)
                .await;
            device.set_http_device_info(fixture.info.clone());
            device.clone()
        };
        (state, device)
    }

    #[tokio::test]
    async fn regression_scene_catalog_cache_hit_filters_empty_names_and_keeps_metadata() {
        let state = State::new();
        let stale = Device::new("TEST-CATALOG", "cached-scene-fixture");
        state
            .device_mut(&stale.sku, &stale.id)
            .await
            .set_scene_catalog(mixed_scene_catalog());

        let catalog = state.device_list_scenes_categorized(&stale).await.unwrap();
        assert_executable_scene_catalog(&catalog);
        assert_eq!(
            state.device_list_scenes(&stale).await.unwrap(),
            vec![" AURORA ", "None"]
        );
    }

    #[tokio::test]
    async fn regression_scene_catalog_empty_only_cache_returns_no_categories_or_names() {
        let state = State::new();
        let device = Device::new("TEST-CATALOG", "empty-cache-fixture");
        state
            .device_mut(&device.sku, &device.id)
            .await
            .set_scene_catalog(test_scene_catalog_cache(None, ""));

        assert!(state
            .device_list_scenes_categorized(&device)
            .await
            .unwrap()
            .is_empty());
        assert!(state.device_list_scenes(&device).await.unwrap().is_empty());
        assert!(
            state
                .device_by_id(&device.id)
                .await
                .unwrap()
                .scene_catalog_cache()
                .is_some(),
            "normalization must not invalidate an existing cache"
        );
    }

    #[tokio::test]
    async fn regression_scene_catalog_refresh_error_filters_cached_fallback() {
        let fixture = SceneCatalogFixture::new(&[], vec![]).await;
        fixture.fail_platform_refresh().await;
        let (state, device) = state_with_scene_fixture(&fixture).await;
        state
            .device_mut(&device.sku, &device.id)
            .await
            .set_scene_catalog(mixed_scene_catalog());

        let catalog = state.device_list_scenes_categorized(&device).await.unwrap();
        assert_executable_scene_catalog(&catalog);
        let canonical = state.device_by_id(&device.id).await.unwrap();
        assert_eq!(
            canonical.scene_catalog_cache().unwrap().platform_signature,
            None,
            "a failed refresh must not adopt a successful-refresh signature"
        );
    }

    #[tokio::test]
    async fn regression_scene_catalog_undoc_filters_empty_and_keeps_grouping_and_media() {
        let mut undoc: Vec<_> = mixed_scene_catalog()
            .categories
            .into_iter()
            .enumerate()
            .map(|(index, category)| crate::undoc_api::LightEffectCategory {
                category_id: index as u32,
                category_name: category.name,
                scenes: category
                    .scenes
                    .into_iter()
                    .map(|scene| undoc_scene(&scene.name, 1))
                    .collect(),
            })
            .collect();
        undoc[0].scenes.push(undoc_scene("Zero code", 0));
        let fixture = SceneCatalogFixture::new(&[], undoc).await;
        let state = State::new();
        let device = Device::new(&fixture.info.sku, &fixture.info.device);

        let catalog = state.device_list_scenes_categorized(&device).await.unwrap();
        assert_executable_scene_catalog(&catalog);
        let canonical = state.device_by_id(&device.id).await.unwrap();
        assert_executable_scene_catalog(&canonical.scene_catalog_cache().unwrap().categories);
    }

    #[tokio::test]
    async fn regression_scene_catalog_platform_fetch_filters_empty_and_keeps_media() {
        let fixture = SceneCatalogFixture::new(
            &["", "AURORA", "None"],
            vec![crate::undoc_api::LightEffectCategory {
                category_id: 1,
                category_name: "Nature".to_string(),
                scenes: vec![undoc_scene("", 1), undoc_scene("aurora", 1)],
            }],
        )
        .await;
        let (state, device) = state_with_scene_fixture(&fixture).await;

        let catalog = state.device_list_scenes_categorized(&device).await.unwrap();
        assert_eq!(catalog.len(), 1);
        assert_eq!(catalog[0].name, "All");
        let names: Vec<_> = catalog[0].scenes.iter().map(|s| s.name.as_str()).collect();
        // The undoc API also contributes a lowercase name via get_scene_caps;
        // preserve that existing exact-name deduplication behavior.
        assert_eq!(names, vec!["AURORA", "aurora", "None"]);
        for scene in &catalog[0].scenes[..2] {
            assert_eq!(scene.icon_urls, vec!["https://example.com/scene.png"]);
            assert_eq!(scene.hint.as_deref(), Some("scene metadata"));
        }
        assert!(catalog[0].scenes[2].icon_urls.is_empty());
        assert_eq!(catalog[0].scenes[2].hint, None);
        let canonical = state.device_by_id(&device.id).await.unwrap();
        assert_eq!(
            serde_json::to_value(&canonical.scene_catalog_cache().unwrap().categories).unwrap(),
            serde_json::to_value(&catalog).unwrap(),
            "freshly stored catalogs must already be executable"
        );
    }

    #[tokio::test]
    async fn regression_scene_catalog_empty_platform_result_stays_uncached_and_recovers() {
        let fixture = SceneCatalogFixture::new(&[""], vec![]).await;
        let (state, device) = state_with_scene_fixture(&fixture).await;

        assert!(state
            .device_list_scenes_categorized(&device)
            .await
            .unwrap()
            .is_empty());
        assert!(state
            .device_by_id(&device.id)
            .await
            .unwrap()
            .scene_catalog_cache()
            .is_none());

        let mut info = fixture.info.clone();
        if let Some(crate::platform_api::DeviceParameters::Enum { options }) =
            &mut info.capabilities[0].parameters
        {
            options[0].name = "Aurora".to_string();
        }
        state
            .device_mut(&device.sku, &device.id)
            .await
            .set_http_device_info(info);
        assert_eq!(
            state.device_list_scenes(&device).await.unwrap(),
            vec!["Aurora"]
        );
    }

    #[tokio::test]
    async fn regression_scene_catalog_empty_refresh_preserves_cache_and_adopts_signature() {
        let fixture = SceneCatalogFixture::new(&[""], vec![]).await;
        let (state, device) = state_with_scene_fixture(&fixture).await;
        state
            .device_mut(&device.sku, &device.id)
            .await
            .set_scene_catalog(mixed_scene_catalog());

        let catalog = state.device_list_scenes_categorized(&device).await.unwrap();
        assert_executable_scene_catalog(&catalog);
        let canonical = state.device_by_id(&device.id).await.unwrap();
        let cached = canonical.scene_catalog_cache().unwrap();
        assert_executable_scene_catalog(&cached.categories);
        assert_eq!(cached.platform_signature, scene_platform_signature(&device));
        assert!(!state.should_refresh_scene_catalog(&canonical, cached).await);
    }

    #[tokio::test]
    async fn regression_scene_catalog_empty_undoc_result_stays_uncached() {
        let fixture = SceneCatalogFixture::new(
            &[],
            vec![crate::undoc_api::LightEffectCategory {
                category_id: 1,
                category_name: "Empty".to_string(),
                scenes: vec![undoc_scene("", 1), undoc_scene("Zero code", 0)],
            }],
        )
        .await;
        let state = State::new();
        let device = Device::new(&fixture.info.sku, &fixture.info.device);
        drop(state.device_mut(&device.sku, &device.id).await);

        assert!(state
            .device_list_scenes_categorized(&device)
            .await
            .unwrap()
            .is_empty());
        assert!(state
            .device_by_id(&device.id)
            .await
            .unwrap()
            .scene_catalog_cache()
            .is_none());
    }

    #[tokio::test]
    async fn test_clear_scene_catalogs_drops_cached_catalog() {
        let state = State::new();
        {
            let mut canonical = state.device_mut("H6001", "AA:BB:CC:DD:EE:FF").await;
            canonical.set_scene_catalog(test_scene_catalog_cache(None, "Aurora"));
        }
        assert!(state
            .device_by_id("AA:BB:CC:DD:EE:FF")
            .await
            .unwrap()
            .scene_catalog_cache()
            .is_some());

        state.clear_scene_catalogs().await;

        assert!(state
            .device_by_id("AA:BB:CC:DD:EE:FF")
            .await
            .unwrap()
            .scene_catalog_cache()
            .is_none());
    }

    #[tokio::test]
    async fn test_scene_catalog_refreshes_when_platform_metadata_arrives() {
        let state = State::new();
        state
            .set_platform_client(GoveeApiClient::new("test-key"))
            .await;

        let mut device = Device::new("H6001", "AA:BB:CC:DD:EE:FF");
        device.http_device_info = Some(http_device_info(&device.id, "lightScene"));
        let stale_undoc_cache = test_scene_catalog_cache(None, "Fallback");

        assert!(
            state
                .should_refresh_scene_catalog(&device, &stale_undoc_cache)
                .await
        );

        let current_cache = SceneCatalogCache {
            platform_signature: scene_platform_signature(&device),
            ..stale_undoc_cache
        };

        assert!(
            !state
                .should_refresh_scene_catalog(&device, &current_cache)
                .await
        );
    }

    /// Drives `device_set_scene` end to end against the capture server and
    /// reads the sensitivity back off the wire.
    ///
    /// The two tests that lived here re-implemented the `match` inside
    /// `device_set_scene` in the test body, so they passed no matter what the
    /// production code did. A test that cannot fail is worse than no test.
    ///
    /// What it guards: the `Device` a control command holds is a clone taken by
    /// `resolve_device_for_control` *before* it acquires the per-device permit,
    /// so a slider write landing while the command queues is absent from it.
    #[tokio::test]
    async fn device_set_scene_sends_the_freshly_stored_sensitivity() {
        use crate::platform_api::test::{capture_server, live_path_guard, music_device};

        let _serialized = live_path_guard();
        let (base_url, captured) = capture_server();

        let info = music_device();
        let state: StateHandle = Arc::new(State::new());
        state
            .set_platform_client(crate::platform_api::GoveeApiClient::new_for_test(
                "test-key", base_url,
            ))
            .await;

        {
            let mut d = state.device_mut(&info.sku, &info.device).await;
            d.set_http_device_info(info.clone());
        }
        let snapshot = state
            .device_by_id(&info.device)
            .await
            .expect("device is in the map");

        // The slider write lands AFTER the caller took its snapshot.
        {
            let mut d = state.device_mut(&info.sku, &info.device).await;
            d.set_music_sensitivity(42);
        }
        assert_eq!(
            snapshot.music_sensitivity(),
            crate::platform_api::DEFAULT_MUSIC_SENSITIVITY,
            "the snapshot must still hold the stale value"
        );

        let before = captured.lock().unwrap_or_else(|e| e.into_inner()).len();
        state
            .device_set_scene(&snapshot, "Music: Rhythm")
            .await
            .expect("device_set_scene succeeds against the capture server");

        let sent = captured.lock().unwrap_or_else(|e| e.into_inner());
        assert_eq!(sent.len(), before + 1, "exactly one request");
        assert_eq!(
            sent[before]["payload"]["capability"]["value"]["sensitivity"], 42,
            "device_set_scene must re-read the preference, not trust its stale snapshot"
        );
    }

    #[tokio::test]
    async fn device_set_scene_uses_snapshot_sensitivity_if_device_left_state() {
        use crate::platform_api::test::{capture_server, live_path_guard, music_device};

        let _serialized = live_path_guard();
        let (base_url, captured) = capture_server();
        let info = music_device();
        let state: StateHandle = Arc::new(State::new());
        state
            .set_platform_client(crate::platform_api::GoveeApiClient::new_for_test(
                "test-key", base_url,
            ))
            .await;

        let mut snapshot = Device::new(&info.sku, &info.device);
        snapshot.set_http_device_info(info);
        snapshot.set_music_sensitivity(7);
        assert!(state.device_by_id(&snapshot.id).await.is_none());

        let before = captured.lock().unwrap_or_else(|e| e.into_inner()).len();
        state
            .device_set_scene(&snapshot, "Music: Rhythm")
            .await
            .expect("a detached snapshot still carries enough data for the request");

        let sent = captured.lock().unwrap_or_else(|e| e.into_inner());
        assert_eq!(sent.len(), before + 1, "exactly one request");
        assert_eq!(
            sent[before]["payload"]["capability"]["value"]["sensitivity"], 7,
            "the fallback must use the caller's snapshot"
        );
    }

    async fn recv_lan_pt_real(sock: &tokio::net::UdpSocket) -> Vec<String> {
        let mut buf = [0u8; 1024];
        let (len, _) = tokio::time::timeout(Duration::from_secs(2), sock.recv_from(&mut buf))
            .await
            .expect("timed out waiting for LAN UDP packet")
            .expect("recv_from failed");
        let parsed: serde_json::Value =
            serde_json::from_slice(&buf[..len]).expect("valid JSON LAN payload");
        assert_eq!(parsed["msg"]["cmd"], "ptReal");
        parsed["msg"]["data"]["command"]
            .as_array()
            .expect("command array")
            .iter()
            .map(|v| v.as_str().expect("base64 string").to_string())
            .collect()
    }

    #[tokio::test]
    async fn h2800_lan_routes_segments_zones_and_gradient_over_udp() {
        const H2800_ID: &str = "H2:80:00:LA:NR:OU:TE:01";
        let sock = tokio::net::UdpSocket::bind(("127.0.0.1", 0))
            .await
            .expect("bind ephemeral loopback UDP socket");
        let port = sock.local_addr().unwrap().port();
        crate::lan_api::set_test_cmd_port(H2800_ID, port);

        let state: StateHandle = Arc::new(State::new());
        let lan_dev = crate::lan_api::LanDevice {
            ip: "127.0.0.1".parse().unwrap(),
            device: H2800_ID.to_string(),
            sku: "H2800".to_string(),
            ble_version_hard: String::new(),
            ble_version_soft: String::new(),
            wifi_version_hard: String::new(),
            wifi_version_soft: String::new(),
        };
        {
            let mut d = state.device_mut("H2800", H2800_ID).await;
            d.set_lan_device(lan_dev);
        }
        let device = state.device_by_id(H2800_ID).await.unwrap();

        // Segment RGB (seg 0, #123456) -> H2800 bitmask at bytes 12..=13
        state
            .device_set_segment_rgb(&device, 0, 0x12, 0x34, 0x56)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            crate::ble::encode_h2800_segment_rgb(&[0], 0x12, 0x34, 0x56)
                .unwrap()
                .base64()
        );

        // Segment brightness 42% (seg 0)
        state
            .device_set_segment_brightness(&device, 0, 42)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            crate::ble::encode_hexa_segment_brightness(&[0], 42)
                .unwrap()
                .base64()
        );

        // Segment brightness 0% -> H2800 RGB (0,0,0) with bitmask at bytes 12..=13
        state
            .device_set_segment_brightness(&device, 8, 0)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            crate::ble::encode_h2800_segment_rgb(&[8], 0, 0, 0)
                .unwrap()
                .base64()
        );

        // Zone toggle: deskLightToggle ON -> 33 36 02 01, leaving other zones None
        state
            .device_set_element_toggle(&device, "deskLightToggle", true)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku(
                "H2800",
                &SetElementToggle {
                    element: 2,
                    on: true,
                }
            )
            .unwrap()
            .base64()
        );
        let updated = state.device_by_id(H2800_ID).await.unwrap();
        assert_eq!(updated.h2800_zone_state.desk, Some(true));
        assert_eq!(updated.h2800_zone_state.ambient, None);
        assert_eq!(updated.h2800_zone_state.wall_wash, None);

        // Gradient toggle ON -> 33 a3 01
        state
            .device_set_gradient_toggle(&device, true)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku("H2800", &crate::ble::SetGradientToggle { on: true })
                .unwrap()
                .base64()
        );
        assert_eq!(
            state.device_by_id(H2800_ID).await.unwrap().gradient_state,
            Some(true)
        );

        // Without LAN, IoT, or Platform API, commands fail cleanly.
        let offline = Device::new("H2800", "H2:80:00:OF:FL:IN:E0:01");
        assert!(state
            .device_set_segment_rgb(&offline, 0, 255, 0, 0)
            .await
            .is_err());
        assert!(state
            .device_set_element_toggle(&offline, "ambientLightToggle", true)
            .await
            .is_err());
        assert!(state
            .device_set_gradient_toggle(&offline, false)
            .await
            .is_err());
    }

    #[tokio::test]
    async fn h2800_hardware_settings_route_over_lan_and_preserve_radar_schedule() {
        const H2800_ID: &str = "H2:80:00:SE:TT:IN:GS:01";
        let sock = tokio::net::UdpSocket::bind(("127.0.0.1", 0))
            .await
            .expect("bind ephemeral loopback UDP socket");
        let port = sock.local_addr().unwrap().port();
        crate::lan_api::set_test_cmd_port(H2800_ID, port);

        let state: StateHandle = Arc::new(State::new());
        let custom_schedule = crate::ble::H2800RadarConfig {
            enabled: false,
            start_hour: 8,
            start_minute: 30,
            duration_hours: 10,
            duration_minutes: 15,
            days_mask: 0x9f,
            distance_code: crate::ble::H2800RadarConfig::DISTANCE_80CM,
            delay_seconds: 120,
            ..crate::ble::H2800RadarConfig::default()
        };
        {
            let mut d = state.device_mut("H2800", H2800_ID).await;
            d.set_lan_device(crate::lan_api::LanDevice {
                ip: "127.0.0.1".parse().unwrap(),
                device: H2800_ID.to_string(),
                sku: "H2800".to_string(),
                ble_version_hard: String::new(),
                ble_version_soft: String::new(),
                wifi_version_hard: String::new(),
                wifi_version_soft: String::new(),
            });
            d.set_h2800_radar_config(custom_schedule);
        }
        let device = state.device_by_id(H2800_ID).await.unwrap();

        // Power-Off Memory -> Stay Off (2)
        state
            .device_set_h2800_power_memory(&device, 2)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku("H2800", &crate::ble::SetH2800PowerMemory { mode: 2 })
                .unwrap()
                .base64()
        );
        assert_eq!(
            state
                .device_by_id(H2800_ID)
                .await
                .unwrap()
                .h2800_power_memory,
            Some(2)
        );
        assert!(state
            .device_set_h2800_power_memory(&device, 3)
            .await
            .is_err());

        // Ambient Brightness Preference -> 65
        state
            .device_set_h2800_brightness_pref(&device, 65)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku(
                "H2800",
                &crate::ble::SetH2800BrightnessPref { pref: 65 }
            )
            .unwrap()
            .base64()
        );
        assert_eq!(
            state
                .device_by_id(H2800_ID)
                .await
                .unwrap()
                .h2800_brightness_pref,
            Some(65)
        );

        // One-Tap Adjust -> 33 4b 03 01
        state
            .device_trigger_h2800_onetap_adjust(&device)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku("H2800", &crate::ble::TriggerH2800OneTapAdjust {})
                .unwrap()
                .base64()
        );

        // Button Indicator -> OFF
        state
            .device_set_h2800_button_indicator(&device, false)
            .await
            .unwrap();
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku(
                "H2800",
                &crate::ble::SetH2800ButtonIndicator { on: false }
            )
            .unwrap()
            .base64()
        );
        assert_eq!(
            state
                .device_by_id(H2800_ID)
                .await
                .unwrap()
                .h2800_button_indicator,
            Some(false)
        );

        // Motion Mode ON -> preserves custom schedule/days/distance/delay!
        state
            .device_set_h2800_motion_mode(&device, true)
            .await
            .unwrap();
        let expected_after_on = crate::ble::H2800RadarConfig {
            enabled: true,
            ..custom_schedule
        };
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku(
                "H2800",
                &crate::ble::SetH2800RadarConfig(expected_after_on)
            )
            .unwrap()
            .base64()
        );

        // Motion Distance -> 1.5m (code 3), preserving enabled=true and custom schedule
        state
            .device_set_h2800_motion_distance(&device, crate::ble::H2800RadarConfig::DISTANCE_150CM)
            .await
            .unwrap();
        let expected_after_dist = crate::ble::H2800RadarConfig {
            distance_code: crate::ble::H2800RadarConfig::DISTANCE_150CM,
            ..expected_after_on
        };
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku(
                "H2800",
                &crate::ble::SetH2800RadarConfig(expected_after_dist)
            )
            .unwrap()
            .base64()
        );

        // Motion Timeout -> 10s clamps to firmware minimum 30s, preserving all other fields
        state
            .device_set_h2800_motion_timeout(&device, 10)
            .await
            .unwrap();
        let expected_after_timeout = crate::ble::H2800RadarConfig {
            delay_seconds: 30,
            ..expected_after_dist
        };
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku(
                "H2800",
                &crate::ble::SetH2800RadarConfig(expected_after_timeout)
            )
            .unwrap()
            .base64()
        );
        assert_eq!(
            state
                .device_by_id(H2800_ID)
                .await
                .unwrap()
                .h2800_radar_config,
            Some(expected_after_timeout)
        );
    }

    fn platform_toggle_cap(instance: &str) -> crate::platform_api::DeviceCapability {
        crate::platform_api::from_json(format!(
            r#"{{
                "type": "devices.capabilities.toggle",
                "instance": "{instance}",
                "parameters": {{
                    "dataType": "ENUM",
                    "options": [
                        {{"name": "on", "value": 1}},
                        {{"name": "off", "value": 0}}
                    ]
                }}
            }}"#
        ))
        .unwrap()
    }

    fn test_undoc_entry(sku: &str, id: &str) -> crate::undoc_api::DeviceEntry {
        crate::platform_api::from_json(format!(
            r#"{{
                "attributesId": 0,
                "device": "{id}",
                "deviceExt": {{
                    "deviceSettings": "{{\"topic\":\"GA/test-{sku}\"}}",
                    "extResources": "{{}}",
                    "lastDeviceData": "{{}}"
                }},
                "deviceName": "Test {sku}",
                "goodsType": 0,
                "groupId": 0,
                "sku": "{sku}",
                "spec": "",
                "supportScene": 0,
                "versionHard": "1.0",
                "versionSoft": "1.0"
            }}"#
        ))
        .unwrap()
    }

    async fn spawn_platform_control_mock(
    ) -> (String, Arc<tokio::sync::Mutex<Vec<serde_json::Value>>>) {
        use axum::{extract::State as AxumState, routing::post, Json, Router};

        type Captured = Arc<tokio::sync::Mutex<Vec<serde_json::Value>>>;

        async fn control(
            AxumState(captured): AxumState<Captured>,
            Json(body): Json<serde_json::Value>,
        ) -> Json<serde_json::Value> {
            let cap_type = body["payload"]["capability"]["type"]
                .as_str()
                .unwrap_or("devices.capabilities.toggle")
                .to_string();
            let instance = body["payload"]["capability"]["instance"]
                .as_str()
                .unwrap_or("unknown")
                .to_string();
            let value = body["payload"]["capability"]["value"].clone();
            captured.lock().await.push(body);
            Json(serde_json::json!({
                "requestId": "test",
                "code": 200,
                "msg": "success",
                "capability": {
                    "type": cap_type,
                    "instance": instance,
                    "value": value,
                    "state": {},
                },
            }))
        }

        let captured: Captured = Arc::new(tokio::sync::Mutex::new(vec![]));
        let app = Router::new()
            .route("/router/api/v1/device/control", post(control))
            .with_state(captured.clone());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind mock platform control server");
        let addr = listener.local_addr().expect("mock local addr");
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (format!("http://{addr}"), captured)
    }

    /// Verifies H2800 radar schedule protection when AWS IoT is configured:
    /// - `h2800_settings_poll_due` is initially true and resets after stamping.
    /// - Before `aa 47 01` has been read back, updating motion settings refuses
    ///   to write `default_schedule()` over LAN so the user's app schedule is
    ///   not overwritten.
    #[tokio::test]
    async fn h2800_radar_update_refuses_to_overwrite_unread_schedule_when_iot_configured() {
        use std::sync::atomic::Ordering;

        const H2800_ID: &str = "H2:80:00:WI:PE:GD:00:01";
        let sock = tokio::net::UdpSocket::bind(("127.0.0.1", 0))
            .await
            .expect("bind ephemeral loopback UDP socket");
        let port = sock.local_addr().unwrap().port();
        crate::lan_api::set_test_cmd_port(H2800_ID, port);

        // Never dropped: destroying a mosquitto client hangs on Windows builds.
        let state: std::mem::ManuallyDrop<StateHandle> =
            std::mem::ManuallyDrop::new(Arc::new(State::new()));
        let client = mosquitto_rs::Client::with_id("g2m-h2800-wipe-guard-test", true).unwrap();
        let (iot, connected) = IotClient::for_test(client);
        state.set_iot_client(iot).await;

        {
            let mut d = state.device_mut("H2800", H2800_ID).await;
            assert!(d.h2800_settings_poll_due());
            d.set_last_h2800_settings_poll();
            assert!(!d.h2800_settings_poll_due());

            d.set_lan_device(crate::lan_api::LanDevice {
                ip: "127.0.0.1".parse().unwrap(),
                device: H2800_ID.to_string(),
                sku: "H2800".to_string(),
                ble_version_hard: String::new(),
                ble_version_soft: String::new(),
                wifi_version_hard: String::new(),
                wifi_version_soft: String::new(),
            });
            d.set_undoc_device_info(test_undoc_entry("H2800", H2800_ID), None);
        }
        let device = state.device_by_id(H2800_ID).await.unwrap();

        // While IoT is disconnected and radar config is unread, refuse to write.
        connected.store(false, Ordering::Relaxed);
        let err = state
            .device_set_h2800_motion_timeout(&device, 120)
            .await
            .expect_err("must not overwrite unread radar schedule while IoT is offline");
        assert!(err.to_string().contains("schedule"), "unexpected: {err:#}");

        // While IoT is connected and radar config is still unread, also refuse
        // to send a default schedule over LAN.
        connected.store(true, Ordering::Relaxed);
        let err = state
            .device_set_h2800_motion_mode(&device, true)
            .await
            .expect_err("must not overwrite unread radar schedule before aa 47 01 arrives");
        assert!(err.to_string().contains("schedule"), "unexpected: {err:#}");

        // Confirm zero LAN UDP packets were emitted by either rejected command.
        let mut buf = [0u8; 64];
        assert!(
            tokio::time::timeout(std::time::Duration::from_millis(50), sock.recv(&mut buf))
                .await
                .is_err(),
            "rejected radar update must not emit any LAN UDP packet"
        );
    }

    /// Verifies toggle transport fallbacks and cache isolation across SKUs:
    /// - Platform fallback in `device_set_gradient_toggle` does not poison
    ///   `device.gradient_state` on non-H2800 lights (e.g. H6199).
    /// - Platform fallback in `device_set_element_toggle` does not poison
    ///   `device.h2800_zone_state` on Platform-only H2800.
    /// - H1270 does not send `33 30` over untested LAN UDP.
    /// - Disconnected AWS IoT falls back to Platform API for H2800 element
    ///   and gradient toggles.
    #[tokio::test]
    async fn toggle_fallbacks_preserve_platform_state_and_isolate_h1270_from_lan() {
        use std::sync::atomic::Ordering;

        let (base_url, captured) = spawn_platform_control_mock().await;

        // Never dropped: destroying a mosquitto client hangs on Windows builds.
        let state: std::mem::ManuallyDrop<StateHandle> =
            std::mem::ManuallyDrop::new(Arc::new(State::new()));
        state
            .set_platform_client(crate::platform_api::GoveeApiClient::new_for_test(
                "test-key", base_url,
            ))
            .await;

        // #2: Non-H2800 (H6199) gradient toggle over Platform must NOT set `gradient_state`.
        const H6199_ID: &str = "H6:19:90:00:00:00:00:01";
        {
            let mut d = state.device_mut("H6199", H6199_ID).await;
            d.http_device_info = Some(crate::platform_api::HttpDeviceInfo {
                sku: "H6199".to_string(),
                device: H6199_ID.to_string(),
                device_name: "RGBIC Strip".to_string(),
                device_type: crate::platform_api::DeviceType::Light,
                capabilities: vec![platform_toggle_cap("gradientToggle")],
            });
        }
        let h6199 = state.device_by_id(H6199_ID).await.unwrap();
        state
            .device_set_gradient_toggle(&h6199, true)
            .await
            .unwrap();
        assert_eq!(
            state.device_by_id(H6199_ID).await.unwrap().gradient_state,
            None,
            "Platform fallback must not cache gradient_state on non-H2800 devices"
        );

        // #3 & #6: H2800 with disconnected IoT and Platform info (no LAN) must
        // fall back cleanly to Platform API without poisoning zone/gradient caches.
        let client = mosquitto_rs::Client::with_id("g2m-toggle-fallback-test", true).unwrap();
        let (iot, connected) = IotClient::for_test(client);
        connected.store(false, Ordering::Relaxed);
        state.set_iot_client(iot).await;

        const H2800_PLAT_ID: &str = "H2:80:00:PL:AT:00:00:01";
        {
            let mut d = state.device_mut("H2800", H2800_PLAT_ID).await;
            d.set_undoc_device_info(test_undoc_entry("H2800", H2800_PLAT_ID), None);
            // Seed stale LAN/IoT cached values to verify Platform fallback
            // clears the toggled entries rather than leaving stale overrides.
            d.set_h2800_zone_toggle("deskLightToggle", true);
            d.set_h2800_zone_toggle("ambientLightToggle", true);
            d.set_gradient_state(false);
            d.http_device_info = Some(crate::platform_api::HttpDeviceInfo {
                sku: "H2800".to_string(),
                device: H2800_PLAT_ID.to_string(),
                device_name: "Monitor Light Bar".to_string(),
                device_type: crate::platform_api::DeviceType::Light,
                capabilities: vec![
                    platform_toggle_cap("deskLightToggle"),
                    platform_toggle_cap("gradientToggle"),
                ],
            });
        }
        let h2800 = state.device_by_id(H2800_PLAT_ID).await.unwrap();
        state
            .device_set_element_toggle(&h2800, "deskLightToggle", false)
            .await
            .unwrap();
        state
            .device_set_gradient_toggle(&h2800, true)
            .await
            .unwrap();

        let h2800_after = state.device_by_id(H2800_PLAT_ID).await.unwrap();
        assert_eq!(
            h2800_after.h2800_zone_state.desk, None,
            "Platform fallback must clear stale h2800_zone_state for the toggled zone"
        );
        assert_eq!(
            h2800_after.h2800_zone_state.ambient,
            Some(true),
            "Platform fallback must leave unrelated zone caches untouched"
        );
        assert_eq!(
            h2800_after.gradient_state, None,
            "Platform fallback must clear stale gradient_state"
        );
        assert_eq!(
            captured.lock().await.len(),
            3,
            "H6199 gradient + H2800 desk + H2800 gradient should all reach Platform API"
        );

        // #4: H1270 with a LAN device (and no IoT/Platform info) must NOT send
        // `33 30` over LAN UDP.
        const H1270_ID: &str = "H1:27:00:00:00:00:00:01";
        let sock = tokio::net::UdpSocket::bind(("127.0.0.1", 0))
            .await
            .expect("bind ephemeral loopback UDP socket for H1270");
        crate::lan_api::set_test_cmd_port(H1270_ID, sock.local_addr().unwrap().port());
        let mut h1270 = Device::new("H1270", H1270_ID);
        h1270.set_lan_device(crate::lan_api::LanDevice {
            ip: "127.0.0.1".parse().unwrap(),
            device: H1270_ID.to_string(),
            sku: "H1270".to_string(),
            ble_version_hard: String::new(),
            ble_version_soft: String::new(),
            wifi_version_hard: String::new(),
            wifi_version_soft: String::new(),
        });
        assert!(
            state
                .device_set_element_toggle(&h1270, "mainLightToggle", true)
                .await
                .is_err(),
            "H1270 without IoT or Platform info must not fall back to LAN ptReal"
        );
        let mut buf = [0u8; 64];
        assert!(
            tokio::time::timeout(std::time::Duration::from_millis(50), sock.recv(&mut buf))
                .await
                .is_err(),
            "H1270 must emit zero LAN UDP packets for element toggles"
        );
    }

    #[tokio::test]
    async fn poll_h2800_settings_requests_iot_status_only_when_lan_is_active() {
        use std::sync::atomic::Ordering;

        // Never dropped: destroying a mosquitto client hangs on Windows builds.
        let state: std::mem::ManuallyDrop<StateHandle> =
            std::mem::ManuallyDrop::new(Arc::new(State::new()));
        let client = mosquitto_rs::Client::with_id("g2m-h2800-status-hydrate-test", true).unwrap();
        let (iot, connected) = IotClient::for_test(client);
        connected.store(true, Ordering::Relaxed);
        state.set_iot_client(iot).await;

        // Combined (LAN + IoT): requests an IoT status snapshot first (so zones,
        // gradient, power-off memory, and brightness pref hydrate despite LAN
        // skipping `poll_iot_api`), then queries 0x48 / 0x47 01.
        const LAN_IOT_ID: &str = "H2:80:00:ST:AT:US:00:01";
        {
            let mut d = state.device_mut("H2800", LAN_IOT_ID).await;
            d.set_lan_device(crate::lan_api::LanDevice {
                ip: "127.0.0.1".parse().unwrap(),
                device: LAN_IOT_ID.to_string(),
                sku: "H2800".to_string(),
                ble_version_hard: String::new(),
                ble_version_soft: String::new(),
                wifi_version_hard: String::new(),
                wifi_version_soft: String::new(),
            });
            d.set_undoc_device_info(test_undoc_entry("H2800", LAN_IOT_ID), None);
        }
        let lan_iot_dev = state.device_by_id(LAN_IOT_ID).await.unwrap();
        let err = state
            .poll_h2800_settings(&lan_iot_dev)
            .await
            .expect_err("unconnected test mosquitto client should surface publish error");
        assert!(
            err.to_string()
                .contains("iot.request_status_update(h2800 settings)"),
            "LAN+IoT H2800 must request an IoT status snapshot first, got: {err:#}"
        );
        assert!(
            !state
                .device_by_id(LAN_IOT_ID)
                .await
                .unwrap()
                .h2800_settings_poll_due(),
            "poll timestamp must be stamped to avoid tight retry loops"
        );

        // IoT-only (no LAN): `poll_iot_api` already calls `request_status_update`,
        // so `poll_h2800_settings` goes straight to `send_real` for 0x48 / 0x47 01.
        const IOT_ONLY_ID: &str = "H2:80:00:ST:AT:US:00:02";
        {
            let mut d = state.device_mut("H2800", IOT_ONLY_ID).await;
            d.set_undoc_device_info(test_undoc_entry("H2800", IOT_ONLY_ID), None);
        }
        let iot_only_dev = state.device_by_id(IOT_ONLY_ID).await.unwrap();
        let err = state
            .poll_h2800_settings(&iot_only_dev)
            .await
            .expect_err("unconnected test mosquitto client should surface publish error");
        assert!(
            err.to_string().contains("iot.send_real(h2800 settings)"),
            "IoT-only H2800 should skip duplicate request_status_update, got: {err:#}"
        );
    }

    #[tokio::test]
    async fn h2800_recalibration_refresh_requests_iot_status_without_lan_client() {
        use std::sync::atomic::Ordering;

        const H2800_ID: &str = "H2:80:00:RE:CA:L0:00:01";
        let state: std::mem::ManuallyDrop<StateHandle> =
            std::mem::ManuallyDrop::new(Arc::new(State::new()));
        let mut device = Device::new("H2800", H2800_ID);
        device.set_undoc_device_info(test_undoc_entry("H2800", H2800_ID), None);

        // With neither LAN client nor IoT client, refresh is a clean no-op.
        assert!(state
            .refresh_h2800_status_after_recalibration(&device, Some(50))
            .await
            .unwrap());

        // With a connected IoT client and no LAN client, refresh requests an
        // IoT status update so HA receives the recalibrated brightness.
        let client = mosquitto_rs::Client::with_id("g2m-h2800-recal-test", true).unwrap();
        let (iot, connected) = IotClient::for_test(client);
        connected.store(true, Ordering::Relaxed);
        state.set_iot_client(iot).await;

        let err = state
            .refresh_h2800_status_after_recalibration(&device, Some(50))
            .await
            .expect_err("unconnected test mosquitto client should surface publish error");
        assert!(
            err.to_string()
                .contains("iot.request_status_update(h2800 recalibration)"),
            "expected IoT recalibration status refresh, got: {err:#}"
        );
    }

    /// Without AWS IoT readback, changing Motion Distance or Motion Timeout
    /// must be refused (so `default_schedule()` with `enabled: false` cannot
    /// silently turn radar sensing off). Once Motion Mode explicitly sets
    /// `enabled`, subsequent timeout and distance edits preserve it.
    #[tokio::test]
    async fn h2800_without_iot_refuses_distance_or_timeout_until_motion_mode_sets_enabled() {
        const H2800_ID: &str = "H2:80:00:NO:IO:T0:00:01";
        let sock = tokio::net::UdpSocket::bind(("127.0.0.1", 0))
            .await
            .expect("bind ephemeral loopback UDP socket");
        let port = sock.local_addr().unwrap().port();
        crate::lan_api::set_test_cmd_port(H2800_ID, port);

        let state: StateHandle = Arc::new(State::new());
        {
            let mut d = state.device_mut("H2800", H2800_ID).await;
            d.set_lan_device(crate::lan_api::LanDevice {
                ip: "127.0.0.1".parse().unwrap(),
                device: H2800_ID.to_string(),
                sku: "H2800".to_string(),
                ble_version_hard: String::new(),
                ble_version_soft: String::new(),
                wifi_version_hard: String::new(),
                wifi_version_soft: String::new(),
            });
        }
        let device = state.device_by_id(H2800_ID).await.unwrap();

        let err = state
            .device_set_h2800_motion_timeout(&device, 300)
            .await
            .expect_err("timeout edit must be refused when radar state is unknown without IoT");
        assert!(
            err.to_string()
                .contains("switch Motion Mode on or off first"),
            "unexpected error: {err:#}"
        );
        let err = state
            .device_set_h2800_motion_distance(&device, crate::ble::H2800RadarConfig::DISTANCE_150CM)
            .await
            .expect_err("distance edit must be refused when radar state is unknown without IoT");
        assert!(
            err.to_string()
                .contains("switch Motion Mode on or off first"),
            "unexpected error: {err:#}"
        );

        let mut buf = [0u8; 64];
        assert!(
            tokio::time::timeout(std::time::Duration::from_millis(50), sock.recv(&mut buf))
                .await
                .is_err(),
            "refused no-IoT radar edits must emit zero LAN UDP packets"
        );

        // Switching Motion Mode ON initializes the 24/7 default schedule with enabled=true.
        state
            .device_set_h2800_motion_mode(&device, true)
            .await
            .unwrap();
        let expected_on = crate::ble::H2800RadarConfig {
            enabled: true,
            ..crate::ble::H2800RadarConfig::default_schedule()
        };
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku("H2800", &crate::ble::SetH2800RadarConfig(expected_on))
                .unwrap()
                .base64()
        );

        // Subsequent timeout edit succeeds and preserves enabled=true.
        state
            .device_set_h2800_motion_timeout(&device, 300)
            .await
            .unwrap();
        let expected_timeout = crate::ble::H2800RadarConfig {
            delay_seconds: 300,
            ..expected_on
        };
        assert_eq!(
            recv_lan_pt_real(&sock).await,
            Base64HexBytes::encode_for_sku(
                "H2800",
                &crate::ble::SetH2800RadarConfig(expected_timeout)
            )
            .unwrap()
            .base64()
        );
        assert_eq!(
            state
                .device_by_id(H2800_ID)
                .await
                .unwrap()
                .h2800_radar_config,
            Some(expected_timeout)
        );
    }

    /// On H1270, the Platform API acknowledges `mainLightToggle` /
    /// `backgroundLightToggle` without changing the light. When AWS IoT is
    /// disconnected, `device_set_element_toggle` must surface the IoT error
    /// rather than falling through to a silent Platform no-op.
    #[tokio::test]
    async fn h1270_element_toggle_errors_when_iot_disconnected_instead_of_platform_noop() {
        use std::sync::atomic::Ordering;

        let (base_url, captured) = spawn_platform_control_mock().await;

        // Never dropped: destroying a mosquitto client hangs on Windows builds.
        let state: std::mem::ManuallyDrop<StateHandle> =
            std::mem::ManuallyDrop::new(Arc::new(State::new()));
        state
            .set_platform_client(crate::platform_api::GoveeApiClient::new_for_test(
                "test-key", base_url,
            ))
            .await;

        let client = mosquitto_rs::Client::with_id("g2m-h1270-iot-down-test", true).unwrap();
        let (iot, connected) = IotClient::for_test(client);
        connected.store(false, Ordering::Relaxed);
        state.set_iot_client(iot).await;

        const H1270_ID: &str = "H1:27:00:IO:TD:OW:N0:01";
        {
            let mut d = state.device_mut("H1270", H1270_ID).await;
            d.set_undoc_device_info(test_undoc_entry("H1270", H1270_ID), None);
            d.http_device_info = Some(crate::platform_api::HttpDeviceInfo {
                sku: "H1270".to_string(),
                device: H1270_ID.to_string(),
                device_name: "H1270 Fixture".to_string(),
                device_type: crate::platform_api::DeviceType::Light,
                capabilities: vec![platform_toggle_cap("mainLightToggle")],
            });
        }
        let h1270 = state.device_by_id(H1270_ID).await.unwrap();

        assert!(
            state
                .device_set_element_toggle(&h1270, "mainLightToggle", true)
                .await
                .is_err(),
            "H1270 must surface the IoT disconnect error rather than falling back to Platform"
        );
        assert!(
            captured.lock().await.is_empty(),
            "H1270 must not hit the Platform no-op toggle endpoint when IoT is disconnected"
        );
    }

    /// When Govee is unreachable at startup, `serve.rs` populates
    /// `undoc_device_info` from cache without starting an IoT client. Toggling
    /// Motion Mode in that state must still refuse to write `default_schedule()`
    /// so an app-configured schedule is not overwritten.
    #[tokio::test]
    async fn h2800_offline_startup_with_cached_undoc_info_refuses_motion_mode_without_iot_client() {
        const H2800_ID: &str = "H2:80:00:OF:FL:ST:00:01";
        let sock = tokio::net::UdpSocket::bind(("127.0.0.1", 0))
            .await
            .expect("bind ephemeral loopback UDP socket");
        crate::lan_api::set_test_cmd_port(H2800_ID, sock.local_addr().unwrap().port());

        let state: StateHandle = Arc::new(State::new());
        {
            let mut d = state.device_mut("H2800", H2800_ID).await;
            d.set_lan_device(crate::lan_api::LanDevice {
                ip: "127.0.0.1".parse().unwrap(),
                device: H2800_ID.to_string(),
                sku: "H2800".to_string(),
                ble_version_hard: String::new(),
                ble_version_soft: String::new(),
                wifi_version_hard: String::new(),
                wifi_version_soft: String::new(),
            });
            d.set_undoc_device_info(test_undoc_entry("H2800", H2800_ID), None);
        }
        let device = state.device_by_id(H2800_ID).await.unwrap();
        assert!(state.get_iot_client().await.is_none());

        let err = state
            .device_set_h2800_motion_mode(&device, true)
            .await
            .expect_err("offline startup with cached undoc_device_info must refuse default write");
        assert!(
            err.to_string().contains("AWS IoT is not connected"),
            "unexpected error: {err:#}"
        );

        let mut buf = [0u8; 64];
        assert!(
            tokio::time::timeout(std::time::Duration::from_millis(50), sock.recv(&mut buf))
                .await
                .is_err(),
            "rejected offline-startup Motion Mode must emit zero LAN UDP packets"
        );
    }

    /// Verifies that the inline radar readback waiter distinguishes genuine
    /// IoT `aa 47 01` readbacks (which advance `h2800_radar_config_read_seq`)
    /// from local optimistic writes and returns the newly arrived schedule.
    #[tokio::test]
    async fn h2800_radar_readback_waiter_adopts_fresh_iot_config_and_ignores_local_writes() {
        const H2800_ID: &str = "H2:80:00:FR:ES:H0:00:01";
        let state: StateHandle = Arc::new(State::new());
        let stale = crate::ble::H2800RadarConfig {
            enabled: true,
            start_hour: 8,
            start_minute: 0,
            duration_hours: 10,
            duration_minutes: 0,
            days_mask: 0x9f,
            distance_code: crate::ble::H2800RadarConfig::DISTANCE_80CM,
            delay_seconds: 60,
            ..crate::ble::H2800RadarConfig::default()
        };
        let fresh_from_app = crate::ble::H2800RadarConfig {
            reserved_head: [0, 0, 0, 1, 0],
            reserved_mid: 5,
            start_hour: 9,
            duration_hours: 12,
            ..stale
        };
        {
            let mut d = state.device_mut("H2800", H2800_ID).await;
            d.set_h2800_radar_config(stale);
        }
        let before_seq = state
            .device_by_id(H2800_ID)
            .await
            .unwrap()
            .h2800_radar_config_read_seq;
        assert_eq!(before_seq, 0);

        // Local optimistic write does not advance read_seq, so waiter times out.
        {
            let mut d = state.device_mut("H2800", H2800_ID).await;
            d.set_h2800_radar_config(crate::ble::H2800RadarConfig {
                delay_seconds: 90,
                ..stale
            });
        }
        assert_eq!(
            state
                .wait_for_h2800_radar_readback(H2800_ID, before_seq, Duration::from_millis(60))
                .await,
            None
        );

        // Concurrent IoT `aa 47 01` readback advances read_seq and wakes waiter.
        let state_bg = Arc::clone(&state);
        tokio::spawn(async move {
            sleep(Duration::from_millis(30)).await;
            state_bg
                .device_mut("H2800", H2800_ID)
                .await
                .set_h2800_radar_config_from_iot(fresh_from_app);
        });
        let readback = state
            .wait_for_h2800_radar_readback(H2800_ID, before_seq, Duration::from_secs(1))
            .await;
        assert_eq!(readback, Some(fresh_from_app));
    }
}
