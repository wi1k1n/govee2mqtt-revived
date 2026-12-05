use anyhow::anyhow;
use once_cell::sync::Lazy;
use parking_lot::{MappedMutexGuard, Mutex, MutexGuard};
use serde::{Deserialize, Deserializer};
use std::any::{Any, TypeId};
use std::collections::HashMap;
use std::sync::Arc;

static MGR: Lazy<PacketManager> = Lazy::new(PacketManager::new);

#[derive(Clone, PartialEq, Eq)]
pub struct HexBytes(Vec<u8>);

impl std::fmt::Debug for HexBytes {
    fn fmt(&self, fmt: &mut std::fmt::Formatter) -> std::fmt::Result {
        fmt.write_fmt(format_args!("{:02X?}", self.0))
    }
}

#[allow(clippy::type_complexity)]
pub struct PacketCodec {
    encode: Box<dyn Fn(&dyn Any) -> anyhow::Result<Vec<u8>> + Sync + Send>,
    decode: Box<dyn Fn(&[u8]) -> anyhow::Result<GoveeBlePacket> + Sync + Send>,
    supported_skus: &'static [&'static str],
    type_id: TypeId,
}

impl PacketCodec {
    pub fn new<T: 'static>(
        supported_skus: &'static [&'static str],
        encode: impl Fn(&T) -> anyhow::Result<Vec<u8>> + 'static + Sync + Send,
        decode: impl Fn(&[u8]) -> anyhow::Result<GoveeBlePacket> + 'static + Sync + Send,
    ) -> Self {
        Self {
            encode: Box::new(move |any| {
                let type_id = TypeId::of::<T>();
                let value = any.downcast_ref::<T>().ok_or_else(|| {
                    anyhow!("cannot downcast to {type_id:?} in PacketCodec encoder")
                })?;
                (encode)(value)
            }),
            decode: Box::new(decode),
            supported_skus,
            type_id: TypeId::of::<T>(),
        }
    }
}

pub struct PacketManager {
    codec_by_sku: Mutex<HashMap<String, HashMap<TypeId, Arc<PacketCodec>>>>,
    all_codecs: Vec<Arc<PacketCodec>>,
}

impl PacketManager {
    fn map_for_sku(&self, sku: &str) -> MappedMutexGuard<'_, HashMap<TypeId, Arc<PacketCodec>>> {
        MutexGuard::map(self.codec_by_sku.lock(), |codecs| {
            codecs.entry(sku.to_string()).or_insert_with(|| {
                let mut map = HashMap::new();

                for codec in &self.all_codecs {
                    if codec.supported_skus.contains(&sku)
                        && map.insert(codec.type_id, codec.clone()).is_some()
                    {
                        eprintln!("Conflicting PacketCodecs for {sku} {:?}", codec.type_id);
                    }
                }

                map
            })
        })
    }

    fn resolve_by_sku(&self, sku: &str, type_id: &TypeId) -> anyhow::Result<Arc<PacketCodec>> {
        let map = self.map_for_sku(sku);

        map.get(type_id)
            .cloned()
            .ok_or_else(|| anyhow!("sku {sku} has no codec for type {type_id:?}"))
    }

    pub fn decode_for_sku(&self, sku: &str, data: &[u8]) -> GoveeBlePacket {
        let map = self.map_for_sku(sku);

        for codec in map.values() {
            if let Ok(value) = (codec.decode)(data) {
                return value;
            }
        }

        GoveeBlePacket::Generic(HexBytes(data.to_vec()))
    }

    pub fn encode_for_sku<T: 'static>(&self, sku: &str, value: &T) -> anyhow::Result<Vec<u8>> {
        let type_id = TypeId::of::<T>();
        let codec = self.resolve_by_sku(sku, &type_id)?;

        (codec.encode)(value)
    }

    pub fn new() -> Self {
        let mut all_codecs = vec![];

        macro_rules! encode_body {
            // Tail case: nothing to do
            ($target:expr,$input:expr,) => {};

            // Match a constant byte; emit it
            ($target:expr,$input:expr, $expected:literal, $($tail:tt)*) => {
                    $target.push($expected);
                    encode_body!($target, $input, $($tail)*);
            };

            // Match a field; emit it from the struct
            ($target:expr, $input:expr, $field_name:ident, $($tail:tt)*) => {
                    $input.$field_name.encode_param($target);
                    encode_body!($target, $input, $($tail)*);
            };
        }

        macro_rules! decode_body {
            // Tail case; verify that remaining bytes are zero
            ($target:expr, $data:expr,) => {
                while !$data.is_empty() {
                    anyhow::ensure!($data[0] == 0);
                    $data = &$data[1..];
                }
            };

            // Match a constant byte; check that it is what we expect
            ($target:expr, $data:expr, $expected:literal, $($tail:tt)*) => {
                    let maybe_byte = $data.get(0);
                    anyhow::ensure!(maybe_byte == Some(&$expected),"expected {} but got {maybe_byte:?}", $expected);
                    $data = &$data[1..];
                    decode_body!($target, $data, $($tail)*);
            };

            // Match a field; parse it into the struct
            ($target:expr, $data:expr, $field_name:ident, $($tail:tt)*) => {
                    let remain = $target.$field_name.decode_param($data)?;
                    $data = remain;
                    decode_body!($target, $data, $($tail)*);
            };
        }

        /// Helper for defining a PacketCodec.
        /// The first param is the list of SKUs which are known to support
        /// this packet.
        /// The second parameter is the name of the type which will be
        /// encoded into raw bytes when encoding. It must impl Default.
        /// The third parameter is the name of the GoveeBlePacket enum
        /// variant that holds that type.
        /// The subsequent parameters are rules that match the bytes
        /// in the packet when decoding, or form the bytes in the packet
        /// when encoding. They are listed in the same sequence that they
        /// have in the packet.
        macro_rules! packet {
            ($skus:expr, $struct:ident, $variant:ident, $($body:tt)*) => {
                PacketCodec::new(
                    $skus,
                    |input_value: &$struct| {
                        let mut bytes = vec![];
                        encode_body!(&mut bytes, input_value, $($body)*);
                        Ok(finish(bytes))
                    },
                    |data| {
                        let mut data = &data[0..data.len().saturating_sub(1)];
                        let mut value = $struct::default();
                        decode_body!(&mut value, data, $($body)*);
                        Ok(GoveeBlePacket::$variant(value))
                    }
                )
            }
        }

        all_codecs.push(packet!(
            &["H7160"],
            SetHumidifierMode,
            SetHumidifierMode,
            0x33,
            0x05,
            mode,
            param,
        ));
        all_codecs.push(packet!(
            &["H7160"],
            NotifyHumidifierMode,
            NotifyHumidifierMode,
            0xaa,
            0x05,
            0x00,
            mode,
            param,
        ));
        all_codecs.push(packet!(
            &["H7160"],
            HumidifierAutoMode,
            NotifyHumidifierAutoMode,
            0xaa,
            0x05,
            0x03,
            target_humidity,
        ));
        all_codecs.push(packet!(
            &["H7160"],
            NotifyHumidifierNightlightParams,
            NotifyHumidifierNightlight,
            0xaa,
            0x1b,
            on,
            brightness,
            r,
            g,
            b,
        ));
        all_codecs.push(packet!(
            &["H7160"],
            SetHumidifierNightlightParams,
            SetHumidifierNightlight,
            0x33,
            0x1b,
            on,
            brightness,
            r,
            g,
            b,
        ));
        all_codecs.push(packet!(
            &["H7170", "H7171", "H7173"],
            NotifyKettleBaseStatus,
            NotifyKettleBaseStatus,
            0xaa,
            0x17,
            0x00,
            status,
        ));
        all_codecs.push(packet!(
            &["H7170", "H7171", "H7173"],
            NotifyKettleHeatingState,
            NotifyKettleHeatingState,
            0xaa,
            0x19,
            state,
        ));
        all_codecs.push(packet!(
            &["H7170", "H7171", "H7173"],
            NotifyKettleKeepWarm,
            NotifyKettleKeepWarm,
            0xaa,
            0x22,
            enabled,
            0x00,
            total_minutes,
            remaining_minutes,
        ));
        all_codecs.push(PacketCodec::new(
            &["Generic:Light"],
            SetSceneCode::encode,
            SetSceneCode::decode,
        ));
        all_codecs.push(packet!(
            &["H5086"],
            NotifyEnergyMonitoring,
            NotifyEnergyMonitoring,
            0xaa,
            0x19,
            on_time_seconds,
            energy_deciwatt_hours,
            voltage_centivolts,
            current_centiamps,
            power_centiwatts,
            power_factor_percent,
        ));

        all_codecs.push(PacketCodec::new(
            &["Generic:Light"],
            SetMusicPalette::encode,
            SetMusicPalette::decode,
        ));
        all_codecs.push(PacketCodec::new(
            &["Generic:Light"],
            SetMusicPaletteFragmented::encode,
            SetMusicPaletteFragmented::decode,
        ));
        all_codecs.push(PacketCodec::new(
            &["Generic:Light"],
            SetMusicInline::encode,
            SetMusicInline::decode,
        ));

        all_codecs.push(packet!(
            &["Generic:Light"],
            SetDevicePower,
            SetDevicePower,
            0x33,
            0x01,
            on,
        ));

        // The H1270 Ceiling Light Ultra has an independently switchable main
        // panel and halo ring. Its mainLightToggle/backgroundLightToggle
        // instances in the Platform API return success but do nothing, so this
        // packet, sent over IoT ptReal, is the only way to control them.
        all_codecs.push(packet!(
            &["H1270"],
            SetElementToggle,
            SetElementToggle,
            0x33,
            0x30,
            element,
            on,
        ));

        all_codecs.push(packet!(
            &["H1270"],
            NotifyElementState,
            NotifyElementState,
            0xaa,
            0x30,
            main,
            background,
        ));

        // The H2800 Smart Monitor Light Bar has 3 independently switchable zones
        // (0=ambient, 1=wall_wash, 2=desk) plus a gradient toggle, all verified
        // over local LAN ptReal and AWS IoT.
        all_codecs.push(packet!(
            &["H2800"],
            SetElementToggle,
            SetElementToggle,
            0x33,
            0x36,
            element,
            on,
        ));

        all_codecs.push(packet!(
            &["H2800"],
            NotifyH2800ZoneState,
            NotifyH2800ZoneState,
            0xaa,
            0x36,
            ambient,
            wall_wash,
            desk,
        ));

        all_codecs.push(packet!(
            &["H2800"],
            SetGradientToggle,
            SetGradientToggle,
            0x33,
            0xa3,
            on,
        ));

        // H2800 reports gradient in `aa 05 15 <on: 0|1> <kelvin_hi> <kelvin_lo> 00*13 <xor>`
        // (status pushes, where bytes 4..=5 carry the active Kelvin value or 0 in RGB mode)
        // and in `aa a3 <on: 0|1> 00*16 <xor>` (direct gradient readback).
        all_codecs.push(PacketCodec::new(
            &["H2800"],
            |value: &NotifyGradientState| Ok(finish(vec![0xaa, 0x05, 0x15, btoi(value.on)])),
            |data| {
                let Ok(frame): Result<&[u8; 20], _> = data.try_into() else {
                    anyhow::bail!("unexpected frame length for H2800 NotifyGradientState");
                };
                let on = match frame {
                    [0xaa, 0x05, 0x15, on @ (0 | 1), _, _, tail @ .., _xor]
                        if tail.iter().all(|&b| b == 0) =>
                    {
                        *on == 1
                    }
                    [0xaa, 0xa3, on @ (0 | 1), tail @ .., _xor] if tail.iter().all(|&b| b == 0) => {
                        *on == 1
                    }
                    _ => anyhow::bail!("unexpected bytes for H2800 NotifyGradientState"),
                };
                Ok(GoveeBlePacket::NotifyGradientState(NotifyGradientState {
                    on,
                }))
            },
        ));

        all_codecs.push(packet!(
            &["H2800"],
            SetH2800PowerMemory,
            SetH2800PowerMemory,
            0x33,
            0x41,
            0x02,
            mode,
        ));

        all_codecs.push(packet!(
            &["H2800"],
            NotifyH2800PowerMemory,
            NotifyH2800PowerMemory,
            0xaa,
            0x41,
            0x02,
            mode,
        ));

        all_codecs.push(packet!(
            &["H2800"],
            SetH2800BrightnessPref,
            SetH2800BrightnessPref,
            0x33,
            0x4b,
            0x02,
            pref,
        ));

        // H2800 reports ambient brightness preference in both the auto-pushed
        // status form (`aa 4b 01 01 02 <pref>`) and the sub-register readback
        // (`aa 4b 02 <pref>`). Reject `aa 4b 01 01 00 00` and out-of-range
        // values outside `1..=100` so an unrelated 0x4b reply never corrupts
        // the preference.
        all_codecs.push(PacketCodec::new(
            &["H2800"],
            |value: &NotifyH2800BrightnessPref| Ok(finish(vec![0xaa, 0x4b, 0x02, value.pref])),
            |data| {
                let Ok(frame): Result<&[u8; 20], _> = data.try_into() else {
                    anyhow::bail!("unexpected frame length for H2800 NotifyH2800BrightnessPref");
                };
                let pref = match frame {
                    [0xaa, 0x4b, 0x01, 0x01, 0x02, pref, tail @ .., _xor]
                        if tail.iter().all(|&b| b == 0) =>
                    {
                        *pref
                    }
                    [0xaa, 0x4b, 0x02, pref, tail @ .., _xor] if tail.iter().all(|&b| b == 0) => {
                        *pref
                    }
                    _ => anyhow::bail!("unsupported 0x4b sub-register"),
                };
                anyhow::ensure!(
                    (1..=100).contains(&pref),
                    "H2800 brightness preference {pref} out of range"
                );
                Ok(GoveeBlePacket::NotifyH2800BrightnessPref(
                    NotifyH2800BrightnessPref { pref },
                ))
            },
        ));

        all_codecs.push(PacketCodec::new(
            &["H2800"],
            |_value: &TriggerH2800OneTapAdjust| Ok(finish(vec![0x33, 0x4b, 0x03, 0x01])),
            |data| {
                let body = data.get(..data.len().saturating_sub(1)).unwrap_or_default();
                let Some(head) = body.get(..4) else {
                    anyhow::bail!("EOF");
                };
                anyhow::ensure!(
                    head == [0x33, 0x4b, 0x03, 0x01]
                        && body.get(4..).unwrap_or_default().iter().all(|&b| b == 0),
                    "unexpected bytes for TriggerH2800OneTapAdjust"
                );
                Ok(GoveeBlePacket::TriggerH2800OneTapAdjust(
                    TriggerH2800OneTapAdjust {},
                ))
            },
        ));

        all_codecs.push(packet!(
            &["H2800"],
            SetH2800ButtonIndicator,
            SetH2800ButtonIndicator,
            0x33,
            0x48,
            on,
        ));

        all_codecs.push(packet!(
            &["H2800"],
            NotifyH2800ButtonIndicator,
            NotifyH2800ButtonIndicator,
            0xaa,
            0x48,
            on,
        ));

        all_codecs.push(PacketCodec::new(
            &["H2800"],
            |value: &SetH2800RadarConfig| Ok(value.0.encode_frame(0x33)),
            |data| {
                let cfg = H2800RadarConfig::decode_frame(data, 0x33)?;
                Ok(GoveeBlePacket::SetH2800RadarConfig(SetH2800RadarConfig(
                    cfg,
                )))
            },
        ));

        all_codecs.push(PacketCodec::new(
            &["H2800"],
            |value: &NotifyH2800RadarConfig| Ok(value.0.encode_frame(0xaa)),
            |data| {
                let cfg = H2800RadarConfig::decode_frame(data, 0xaa)?;
                Ok(GoveeBlePacket::NotifyH2800RadarConfig(
                    NotifyH2800RadarConfig(cfg),
                ))
            },
        ));

        Self {
            codec_by_sku: Mutex::new(HashMap::new()),
            all_codecs: all_codecs.into_iter().map(Arc::new).collect(),
        }
    }
}

pub trait DecodePacketParam {
    fn decode_param<'a>(&mut self, data: &'a [u8]) -> anyhow::Result<&'a [u8]>;
    fn encode_param(&self, target: &mut Vec<u8>);
}

impl DecodePacketParam for u8 {
    fn decode_param<'a>(&mut self, data: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        *self = *data.first().ok_or_else(|| anyhow!("EOF"))?;
        Ok(&data[1..])
    }

    fn encode_param(&self, target: &mut Vec<u8>) {
        target.push(*self);
    }
}

impl DecodePacketParam for u16 {
    fn decode_param<'a>(&mut self, data: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        let lo = *data.first().ok_or_else(|| anyhow!("EOF"))?;
        let hi = *data.get(1).ok_or_else(|| anyhow!("EOF"))?;
        *self = ((hi as u16) << 8) | lo as u16;
        Ok(&data[2..])
    }

    fn encode_param(&self, target: &mut Vec<u8>) {
        let hi = (*self >> 8) as u8;
        let lo = (*self & 0xff) as u8;
        target.push(lo);
        target.push(hi);
    }
}

/// A 16-bit value that is encoded big-endian, unlike u16
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub struct BigEndian16(pub u16);

impl DecodePacketParam for BigEndian16 {
    fn decode_param<'a>(&mut self, data: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        let bytes = data.get(..2).ok_or_else(|| anyhow!("EOF"))?;
        self.0 = u16::from_be_bytes([bytes[0], bytes[1]]);
        Ok(&data[2..])
    }

    fn encode_param(&self, target: &mut Vec<u8>) {
        target.extend_from_slice(&self.0.to_be_bytes());
    }
}

/// A 24-bit value that is encoded big-endian
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub struct BigEndian24(pub u32);

impl DecodePacketParam for BigEndian24 {
    fn decode_param<'a>(&mut self, data: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        let bytes = data.get(..3).ok_or_else(|| anyhow!("EOF"))?;
        self.0 = u32::from_be_bytes([0, bytes[0], bytes[1], bytes[2]]);
        Ok(&data[3..])
    }

    fn encode_param(&self, target: &mut Vec<u8>) {
        target.extend_from_slice(&self.0.to_be_bytes()[1..]);
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub struct SetHumidifierNightlightParams {
    pub on: bool,
    pub r: u8,
    pub g: u8,
    pub b: u8,
    pub brightness: u8,
}

impl From<NotifyHumidifierNightlightParams> for SetHumidifierNightlightParams {
    fn from(val: NotifyHumidifierNightlightParams) -> Self {
        SetHumidifierNightlightParams {
            on: val.on,
            r: val.r,
            g: val.g,
            b: val.b,
            brightness: val.brightness,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub struct NotifyHumidifierNightlightParams {
    pub on: bool,
    pub r: u8,
    pub g: u8,
    pub b: u8,
    pub brightness: u8,
}

/// Data is offset by 128 with increments of 1%,
/// so 0% is 128, 100% is 228%
#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
pub struct TargetHumidity(u8);

impl From<TargetHumidity> for u8 {
    fn from(val: TargetHumidity) -> Self {
        val.0
    }
}

impl DecodePacketParam for TargetHumidity {
    fn decode_param<'a>(&mut self, data: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        self.0.decode_param(data)
    }

    fn encode_param(&self, target: &mut Vec<u8>) {
        target.push(self.0);
    }
}

impl TargetHumidity {
    pub fn as_percent(&self) -> u8 {
        self.0 & 0x7f
    }

    pub fn into_inner(self) -> u8 {
        self.0
    }

    pub fn from_percent(percent: u8) -> Self {
        Self(percent + 128)
    }
}

#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct SetHumidifierMode {
    pub mode: u8,
    pub param: u8,
}

#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct NotifyHumidifierMode {
    pub mode: u8,
    pub param: u8,
}

#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct HumidifierAutoMode {
    pub target_humidity: TargetHumidity,
}

/// Per-model adjustments that must be applied to the raw `scenceParam`
/// data before it is framed into BLE packets.
///
/// Govee's own app rewrites the leading bytes of the scene parameters on a
/// per-model basis. Sending the generic form to a model that expects a
/// different prefix is accepted by the device but silently ignored, so the
/// scene simply never activates.
///
/// The table is derived from the reference implementation at
/// <https://github.com/AlgoClaw/Govee/blob/main/decoded/v1.2/model_specific_parameters.json>
/// The H607C and H60B0 entries come instead from tests on those lamps
/// (fleshinachair/govee2mqtt-revived#5).
struct ScenePrefixRules {
    skus: &'static [&'static str],
    /// The multi-packet line prefix. Almost every model uses 0xa3.
    line_prefix: u8,
    /// `(marker, length)` of a header to drop before the prefixes are applied,
    /// for models whose parameters begin with a marker byte and a length
    /// instead of with the scene data.
    header: Option<(u8, usize)>,
    /// Ordered (prefix_to_remove, prefix_to_add) pairs. The first entry whose
    /// `prefix_to_remove` matches the start of the scene parameters wins.
    prefixes: &'static [(&'static [u8], &'static [u8])],
}

/// Used for any model without a specific entry below. This matches the
/// behaviour that govee2mqtt had for every model prior to this table existing.
const GENERIC_SCENE_RULES: ScenePrefixRules = ScenePrefixRules {
    skus: &[],
    line_prefix: 0xa3,
    header: None,
    prefixes: &[(&[], &[0x02])],
};

const SCENE_PREFIX_RULES: &[ScenePrefixRules] = &[
    // Every parameterised scene in this model's library is `sceneType` 6 and
    // starts with 0x0a. The lamp wants those bytes as they are: with the
    // generic 0x02 in front it plays a different animation. Scenes with no
    // parameters keep the generic form, which was not tried without it.
    ScenePrefixRules {
        skus: &["H607C"],
        line_prefix: 0xa3,
        header: None,
        prefixes: &[(&[0x0a], &[0x0a]), (&[], &[0x02])],
    },
    // Same scene data as the H607C, but wrapped: `51 <length, 2 bytes>`, the
    // 0x0a block, then a second length-prefixed block. The lamp ignores the
    // upload with the header on it, and plays a different animation with the
    // generic 0x02 in front. Everything after the header, sent as one upload,
    // matched the Platform API by eye.
    ScenePrefixRules {
        skus: &["H60B0"],
        line_prefix: 0xa3,
        header: Some((0x51, 3)),
        prefixes: &[(&[0x0a], &[0x0a]), (&[], &[0x02])],
    },
    ScenePrefixRules {
        skus: &["H6022"],
        line_prefix: 0xa3,
        header: None,
        prefixes: &[(&[0x41], &[0x58, 0x5a]), (&[0x00], &[0x04])],
    },
    ScenePrefixRules {
        skus: &["H6066"],
        line_prefix: 0xa3,
        header: None,
        prefixes: &[(&[0x12, 0x00, 0x00, 0x00, 0x00], &[0x04]), (&[0x1d], &[])],
    },
    ScenePrefixRules {
        skus: &["H6065"],
        line_prefix: 0xa3,
        header: None,
        prefixes: &[
            (&[0x12, 0x00, 0x0c, 0x00, 0x0f], &[0x04]),
            (&[0x12, 0x00, 0x00, 0x00, 0x00], &[0x04]),
        ],
    },
    ScenePrefixRules {
        skus: &["H6092"],
        line_prefix: 0xa3,
        header: None,
        prefixes: &[(&[0x21], &[0x56, 0x0b])],
    },
    ScenePrefixRules {
        skus: &["H6052"],
        line_prefix: 0xa3,
        header: None,
        prefixes: &[(&[0x01, 0x11], &[0x07])],
    },
    // These models take the scene parameters unmodified.
    ScenePrefixRules {
        skus: &["H610A", "H6079"],
        line_prefix: 0xa3,
        header: None,
        prefixes: &[],
    },
    ScenePrefixRules {
        skus: &["H70C4"],
        line_prefix: 0xa4,
        header: None,
        prefixes: &[],
    },
];

impl ScenePrefixRules {
    fn for_sku(sku: &str) -> &'static ScenePrefixRules {
        SCENE_PREFIX_RULES
            .iter()
            .find(|rules| rules.skus.contains(&sku))
            .unwrap_or(&GENERIC_SCENE_RULES)
    }

    /// Strip the model's expected prefix and substitute the replacement.
    /// If no rule matches, the parameters are used verbatim.
    fn apply(&self, params: Vec<u8>) -> Vec<u8> {
        let params = match self.header {
            Some((marker, len)) if params.first() == Some(&marker) && params.len() > len => {
                params[len..].to_vec()
            }
            _ => params,
        };
        for (remove, add) in self.prefixes {
            if params.starts_with(remove) {
                let mut result = add.to_vec();
                result.extend_from_slice(&params[remove.len()..]);
                return result;
            }
        }
        params
    }
}

/// Reported by the H717x kettles in the `aa 17 00 <status>` status frame.
///
/// Observed on an H7170 (firmware 1.00.24):
///
/// * `0x00` - sitting on the base
/// * `0x01` - heating was interrupted because the kettle ran out of water
///   (boil-dry protection). Sent together with the Govee Home app's
///   "interrupted as it is running out of water" notification, and held
///   until the kettle was lifted off the base.
/// * `0x02` - lifted off the base
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyKettleBaseStatus {
    pub status: u8,
}

impl NotifyKettleBaseStatus {
    pub const OUT_OF_WATER: u8 = 0x01;
    pub const OFF_BASE: u8 = 0x02;

    pub fn is_out_of_water(&self) -> bool {
        self.status == Self::OUT_OF_WATER
    }

    /// The kettle reports out-of-water while it is still sitting on
    /// the base, so anything other than off-base counts as on the base.
    pub fn is_on_base(&self) -> bool {
        self.status != Self::OFF_BASE
    }
}

/// Reported by the H717x kettles in the `aa 19 <state>` frame of their
/// status report. The kettle also pushes longer `aa 19` frames when the
/// state changes; those are followed by a status report, so only the
/// status form is decoded.
///
/// Observed on an H7170 (firmware 1.00.24):
///
/// * `0x00` - idle (not heating)
/// * `0x01` - heating to the target temperature
/// * `0x02` - target reached, keeping warm. The kettle sends nothing
///   when it briefly reheats during keep-warm.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyKettleHeatingState {
    pub state: u8,
}

impl NotifyKettleHeatingState {
    pub const IDLE: u8 = 0x00;
    pub const HEATING: u8 = 0x01;
    pub const KEEPING_WARM: u8 = 0x02;

    /// A human readable label, or None for values not yet understood.
    pub fn label(&self) -> Option<&'static str> {
        match self.state {
            Self::IDLE => Some("Idle"),
            Self::HEATING => Some("Heating"),
            Self::KEEPING_WARM => Some("Keeping warm"),
            _ => None,
        }
    }

    pub fn is_keeping_warm(&self) -> bool {
        self.state == Self::KEEPING_WARM
    }
}

/// Reported by the H717x kettles in the `aa 22 <enabled> 00 <total>
/// <remaining>` status frame. On an H7170 the total was 120 minutes and
/// the remaining minutes counted down by one per minute during
/// keep-warm, then reset to the total once the kettle started heating
/// again.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyKettleKeepWarm {
    pub enabled: u8,
    pub total_minutes: u8,
    pub remaining_minutes: u8,
}

#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct SetSceneCode {
    code: u16,
    scence_param: String,
    sku: String,
}

impl SetSceneCode {
    pub fn new(code: u16, scence_param: String, sku: String) -> Self {
        Self {
            code,
            scence_param,
            sku,
        }
    }

    /// For reference, see:
    /// <https://github.com/egold555/Govee-Reverse-Engineering/issues/11#issuecomment-2565692233>
    /// <https://github.com/AlgoClaw/Govee/blob/main/decoded/explanation>
    fn encode(&self) -> anyhow::Result<Vec<u8>> {
        let bytes = data_encoding::BASE64.decode(self.scence_param.as_bytes())?;

        let rules = ScenePrefixRules::for_sku(&self.sku);
        let bytes = rules.apply(bytes);

        let mut data = vec![rules.line_prefix, 0x00, 0x01, 0x00 /* line count */];
        let mut num_lines = 0u8;
        let mut last_line_marker = 1;

        for b in bytes {
            if data.len().is_multiple_of(19) {
                num_lines += 1;

                data.push(rules.line_prefix);
                last_line_marker = data.len();

                data.push(num_lines);
            }

            data.push(b);
        }
        // The last line uses 0xff as the indicator, rather than its line number
        data[last_line_marker] = 0xff;
        // back-patch the number of lines into the packet
        data[3] = num_lines + 1;

        // Now apply padding and checksums
        let mut padded = vec![];
        for chunk in data.chunks(19) {
            let mut padded_chunk = chunk.to_vec();
            padded_chunk = finish(padded_chunk);
            padded.append(&mut padded_chunk);
        }

        // and finally encode the scene code as the final packet "line"
        let hi = (self.code >> 8) as u8;
        let lo = (self.code & 0xff) as u8;
        padded.append(&mut finish(vec![0x33, 0x05, 0x04, lo, hi]));
        Ok(padded)
    }

    fn decode(_data: &[u8]) -> anyhow::Result<GoveeBlePacket> {
        anyhow::bail!("SetSceneCode::decode is not implemented");
    }
}

/// Music mode with a caller-chosen colour palette, over the device's
/// internal protocol. A sibling of [`SetSceneCode`]: same `a3`
/// fragmentation, and the activation opcode is in the same `33 05 XX`
/// "set mode, subtype" family (subtype `0x13` = music, `0x04` = scene).
///
/// Frame sequence (each frame padded to 19 bytes + XOR checksum):
///
/// ```text
/// a3 00 01 02 41 <profile> <ncolors> <first 12 palette bytes>
/// a3 ff <remaining palette bytes>
/// 33 05 13 <profile> <sensitivity>
/// ```
///
/// The palette body is `ncolors` RGB triples; with at most 7 colours the
/// classic dialect always fits in exactly two `a3` fragments. `profile`
/// is the SKU-specific style id from [`crate::music::music_profile`] —
/// it is not the Platform API's `musicMode` enum value.
///
/// Frame layout captured from app traffic. Hardware verification: 2- and
/// 5-colour writes (the latter exercising a non-empty `a3 ff` spill) were
/// accepted by an H607C, confirmed via its IoT ptReal echo and `aa 05 13`
/// read-back (`proof/music-palette-runtime.log`,
/// `proof/music-palette-spill-runtime.log`). Other palette sizes are
/// golden-tested against the Python reference only. Methodology and
/// per-frame semantics in `docs/MUSIC_MODE.md`.
#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct SetMusicPalette {
    pub profile: u8,
    pub colors: Vec<[u8; 3]>,
    pub sensitivity: u8,
}

impl SetMusicPalette {
    fn encode(&self) -> anyhow::Result<Vec<u8>> {
        anyhow::ensure!(
            (1..=7).contains(&self.colors.len()),
            "music palette wants 1..=7 colours, got {}",
            self.colors.len()
        );
        anyhow::ensure!(
            self.sensitivity <= 100,
            "sensitivity is a percentage, got {}",
            self.sensitivity
        );

        let flat: Vec<u8> = self.colors.iter().flatten().copied().collect();
        let (head, rest) = flat.split_at(flat.len().min(12));

        let mut first = vec![
            0xa3,
            0x00,
            0x01,
            0x02,
            0x41,
            self.profile,
            self.colors.len() as u8,
        ];
        first.extend_from_slice(head);

        let mut second = vec![0xa3, 0xff];
        second.extend_from_slice(rest);

        let mut frames = finish(first);
        frames.append(&mut finish(second));
        frames.append(&mut finish(vec![
            0x33,
            0x05,
            0x13,
            self.profile,
            self.sensitivity,
        ]));
        Ok(frames)
    }

    fn decode(_data: &[u8]) -> anyhow::Result<GoveeBlePacket> {
        anyhow::bail!("SetMusicPalette::decode is not implemented");
    }
}

/// The most colours the fragmented music dialect takes: what the Govee app
/// offers on the H7025, and the count proven over the LAN.
pub const FRAGMENTED_MUSIC_MAX_COLORS: usize = 8;

/// Music mode with a palette for the SKUs that take one `41` flow cut into
/// `a3` fragments (H7025, H61E5, H8057; [`crate::music::MusicDialect`]).
/// The classic [`SetMusicPalette`] puts 12 palette bytes in the first
/// fragment and everything else in `a3 ff`; this dialect slices a single
/// flow instead, and each style has parameter bytes after the colours
/// that the light depends on.
///
/// Frame sequence (each frame padded to 19 bytes + XOR checksum):
///
/// ```text
/// 33 04 <brightness>
/// a3 00 01 <nfrags> <flow[0..15]>
/// a3 01 <flow[15..32]>               (only when the rest exceeds tail_max)
/// a3 ff <rest>                       (at most tail_max bytes)
/// 33 05 13 <profile> <sensitivity>
///
/// flow = 41 <profile> <ncolors> <RGB>*ncolors <tail>
/// ```
///
/// `nfrags` counts every `a3` frame, the `a3 ff` included. `tail_max` is 8
/// on the H7025, which is how its app slices (a 2-fragment write with 10
/// bytes in `a3 ff` was also accepted by the light, so this is fidelity,
/// not a device limit), and 17 on the H61E5 and H8057. The brightness
/// frame mirrors the app, which always sends the current slider value
/// first.
///
/// Verified byte for byte against eight H7025 app captures (1, 3, 4 and 8
/// colours, with and without a background colour, every style), each
/// replayed to the light over the LAN; on the H61E5 and H8057 against
/// writes the lights acknowledged and read back. Golden tests below carry
/// those bytes.
#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct SetMusicPaletteFragmented {
    pub profile: u8,
    pub colors: Vec<[u8; 3]>,
    /// Style parameter bytes after the colours, background colour included.
    pub tail: Vec<u8>,
    /// Most bytes the final `a3 ff` fragment may carry.
    pub tail_max: usize,
    /// Brightness percentage for the leading `33 04` frame.
    pub brightness: u8,
    pub sensitivity: u8,
}

impl SetMusicPaletteFragmented {
    fn encode(&self) -> anyhow::Result<Vec<u8>> {
        anyhow::ensure!(
            (1..=FRAGMENTED_MUSIC_MAX_COLORS).contains(&self.colors.len()),
            "music palette wants 1..={FRAGMENTED_MUSIC_MAX_COLORS} colours, got {}",
            self.colors.len()
        );
        anyhow::ensure!(
            self.sensitivity <= 100,
            "sensitivity is a percentage, got {}",
            self.sensitivity
        );
        anyhow::ensure!(
            (1..=100).contains(&self.brightness),
            "brightness is a percentage from 1, got {}",
            self.brightness
        );
        anyhow::ensure!(
            (1..=17).contains(&self.tail_max),
            "the final fragment carries 1..=17 bytes, not {}",
            self.tail_max
        );

        let mut flow = vec![0x41, self.profile, self.colors.len() as u8];
        flow.extend(self.colors.iter().flatten());
        flow.extend_from_slice(&self.tail);

        let (head, mut rest) = flow.split_at(flow.len().min(15));
        let mut middle: Vec<Vec<u8>> = vec![];
        while rest.len() > self.tail_max {
            let (chunk, remaining) = rest.split_at(rest.len().min(17));
            let mut fragment = vec![0xa3, (middle.len() + 1) as u8];
            fragment.extend_from_slice(chunk);
            middle.push(fragment);
            rest = remaining;
        }

        let mut first = vec![0xa3, 0x00, 0x01, (2 + middle.len()) as u8];
        first.extend_from_slice(head);

        let mut last = vec![0xa3, 0xff];
        last.extend_from_slice(rest);

        let mut frames = finish(vec![0x33, 0x04, self.brightness]);
        frames.append(&mut finish(first));
        for fragment in middle {
            frames.append(&mut finish(fragment));
        }
        frames.append(&mut finish(last));
        frames.append(&mut finish(vec![
            0x33,
            0x05,
            0x13,
            self.profile,
            self.sensitivity,
        ]));
        Ok(frames)
    }

    fn decode(_data: &[u8]) -> anyhow::Result<GoveeBlePacket> {
        anyhow::bail!("SetMusicPaletteFragmented::decode is not implemented");
    }
}

/// Music styles that take no palette: Rhythm on the H7025; Rhythm,
/// Spectrum, Energic and Rolling on the H61E5. Their one colour rides in
/// the activation frame, and no `a3` frame is sent:
///
/// ```text
/// 33 04 <brightness>
/// 33 05 13 <profile> <sensitivity> <calm 0|1> 01 <R G B>
/// ```
///
/// `calm` is the app's Soft (1) versus Dynamic (0) switch; the `01` says a
/// colour follows. From H7025 app captures (replayed over the LAN) and
/// the H61E5 read-back, which also showed that a second colour here is
/// dropped by the light.
#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct SetMusicInline {
    pub profile: u8,
    pub color: [u8; 3],
    pub calm: bool,
    /// Brightness percentage for the leading `33 04` frame.
    pub brightness: u8,
    pub sensitivity: u8,
}

impl SetMusicInline {
    fn encode(&self) -> anyhow::Result<Vec<u8>> {
        anyhow::ensure!(
            self.sensitivity <= 100,
            "sensitivity is a percentage, got {}",
            self.sensitivity
        );
        anyhow::ensure!(
            (1..=100).contains(&self.brightness),
            "brightness is a percentage from 1, got {}",
            self.brightness
        );

        let mut frames = finish(vec![0x33, 0x04, self.brightness]);
        let mut activation = vec![
            0x33,
            0x05,
            0x13,
            self.profile,
            self.sensitivity,
            self.calm as u8,
            0x01,
        ];
        activation.extend_from_slice(&self.color);
        frames.append(&mut finish(activation));
        Ok(frames)
    }

    fn decode(_data: &[u8]) -> anyhow::Result<GoveeBlePacket> {
        anyhow::bail!("SetMusicInline::decode is not implemented");
    }
}

#[derive(Clone, Default, Debug, PartialEq, Eq)]
pub struct SetDevicePower {
    pub on: bool,
}

/// Turns one light element of a multi-element fixture on or off.
/// Element 0 is the main panel, element 1 the background/halo ring.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct SetElementToggle {
    pub element: u8,
    pub on: bool,
}

/// The device reports the state of *both* elements in a single packet,
/// whichever element index was queried.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyElementState {
    pub main: bool,
    pub background: bool,
}

/// Reported by the H2800 Smart Monitor Light Bar in `aa 36 <ambient> <wall_wash> <desk>`.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyH2800ZoneState {
    pub ambient: bool,
    pub wall_wash: bool,
    pub desk: bool,
}

/// Toggles color gradient blending (`33 a3 <on>` on H2800).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct SetGradientToggle {
    pub on: bool,
}

/// Reported gradient state (`aa 05 15 <on> ...` on H2800).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyGradientState {
    pub on: bool,
}

/// Sets H2800 Power-Off Memory behavior (`33 41 02 <0|1|2>`):
/// 0 = previous status, 1 = stay on, 2 = stay off.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct SetH2800PowerMemory {
    pub mode: u8,
}

/// Reported H2800 Power-Off Memory (`aa 41 02 <0|1|2>`).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyH2800PowerMemory {
    pub mode: u8,
}

/// Sets H2800 Ambient Light Brightness Preference (`33 4b 02 <1..=100>`).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct SetH2800BrightnessPref {
    pub pref: u8,
}

/// Reported H2800 Ambient Light Brightness Preference (`aa 4b 01 01 02 <pref>`
/// or `aa 4b 02 <pref>`).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyH2800BrightnessPref {
    pub pref: u8,
}

/// Triggers the H2800 One-Tap Adjust ambient calibration fade (`33 4b 03 01`).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct TriggerH2800OneTapAdjust {}

/// Toggles the H2800 physical button indicator LED (`33 48 <0|1>`).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct SetH2800ButtonIndicator {
    pub on: bool,
}

/// Reported H2800 button indicator LED state (`aa 48 <0|1>`).
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyH2800ButtonIndicator {
    pub on: bool,
}

/// Motion Mode / mmWave radar configuration on the H2800 (`33 47 01 ...` write,
/// `aa 47 01 ...` readback).
///
/// Layout (hardware-verified on H2800 FW BLE 1.00.21 / Wi-Fi 1.01.14):
/// - byte 2: `0x01` sub-page (`0x00` always reads back zeros)
/// - bytes 3..=7: opaque header bytes preserved verbatim (e.g. `[0, 0, 0, 0, 0]` or `[0, 0, 0, 1, 0]`)
/// - byte 8: `enabled` (`0` = off, `1` = on)
/// - bytes 9..=10: `start_hour` (`0..=23`), `start_minute` (`0..=59`)
/// - bytes 11..=12: `duration_hours`, `duration_minutes` (`end - start`, not end clock time)
/// - byte 13: weekday repeat bitmask (`0x00` or `0x80 | (Mon<<0 .. Sun<<6)`)
/// - byte 14: opaque byte preserved verbatim (observed as `0x00` or `0x05`)
/// - byte 15: `distance_code` (`2` = 80cm, `3` = 1.5m)
/// - bytes 16..=17: `delay_seconds` (u16 LE; firmware accepts `30..=900` s)
/// - byte 18: opaque trailing byte preserved verbatim
///
/// Note on presence sensing: hardware probing confirmed no raw occupied or
/// countdown MCU register exists. For dark local-LAN presence sensing, keeping
/// `ambientLightToggle=ON` with all 16 RGBIC segments at `(0,0,0)` and
/// `wallWashingLightToggle=OFF`, `deskLightToggle=OFF` lets the radar drive
/// `onOff` `ON`/`OFF` while keeping the bar visually dark. Separately, the
/// H2800 broadcasts BLE manufacturer ID `0xef88` strictly on radar wake-up
/// (never on button presses or LAN commands), which can be observed externally
/// via an ESPHome Bluetooth Proxy or HA Passive BLE monitor.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct H2800RadarConfig {
    pub reserved_head: [u8; 5],
    pub enabled: bool,
    pub start_hour: u8,
    pub start_minute: u8,
    pub duration_hours: u8,
    pub duration_minutes: u8,
    pub days_mask: u8,
    pub reserved_mid: u8,
    pub distance_code: u8,
    pub delay_seconds: u16,
    pub reserved_tail: u8,
}

impl H2800RadarConfig {
    pub const DISTANCE_80CM: u8 = 2;
    pub const DISTANCE_150CM: u8 = 3;
    pub const MIN_DELAY_SECONDS: u16 = 30;
    pub const MAX_DELAY_SECONDS: u16 = 900;

    /// Sensible 24/7 default used only when modifying a radar field in LAN-only
    /// mode before any `aa 47 01` readback has arrived from AWS IoT.
    pub fn default_schedule() -> Self {
        Self {
            reserved_head: [0; 5],
            enabled: false,
            start_hour: 0,
            start_minute: 0,
            duration_hours: 23,
            duration_minutes: 59,
            days_mask: 0xff,
            reserved_mid: 0,
            distance_code: Self::DISTANCE_80CM,
            delay_seconds: 60,
            reserved_tail: 0,
        }
    }

    fn encode_frame(&self, head: u8) -> Vec<u8> {
        let [r3, r4, r5, r6, r7] = self.reserved_head;
        let [dlo, dhi] = self.delay_seconds.to_le_bytes();
        finish(vec![
            head,
            0x47,
            0x01,
            r3,
            r4,
            r5,
            r6,
            r7,
            btoi(self.enabled),
            self.start_hour,
            self.start_minute,
            self.duration_hours,
            self.duration_minutes,
            self.days_mask,
            self.reserved_mid,
            self.distance_code,
            dlo,
            dhi,
            self.reserved_tail,
        ])
    }

    fn decode_frame(data: &[u8], expected_head: u8) -> anyhow::Result<Self> {
        let Ok(
            &[head, 0x47, 0x01, r3, r4, r5, r6, r7, enabled @ (0 | 1), start_hour, start_minute, duration_hours, duration_minutes, days_mask, reserved_mid, distance_code, dlo, dhi, reserved_tail, _xor],
        ) = <&[u8; 20]>::try_from(data)
        else {
            anyhow::bail!("unexpected layout for H2800 radar config frame");
        };
        anyhow::ensure!(
            head == expected_head,
            "unexpected head byte for H2800 radar config frame"
        );
        anyhow::ensure!(
            start_hour <= 23
                && start_minute <= 59
                && duration_hours <= 24
                && duration_minutes <= 59,
            "out-of-range schedule time in H2800 radar config frame"
        );
        Ok(Self {
            reserved_head: [r3, r4, r5, r6, r7],
            enabled: enabled == 1,
            start_hour,
            start_minute,
            duration_hours,
            duration_minutes,
            days_mask,
            reserved_mid,
            distance_code,
            delay_seconds: u16::from_le_bytes([dlo, dhi]),
            reserved_tail,
        })
    }
}

#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct SetH2800RadarConfig(pub H2800RadarConfig);

#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyH2800RadarConfig(pub H2800RadarConfig);

/// Query frame for H2800 Power-Off Memory mode (`aa 41 02`).
pub fn query_h2800_power_memory() -> Base64HexBytes {
    Base64HexBytes::with_bytes(vec![0xaa, 0x41, 0x02])
}

/// Query frame for H2800 Ambient Brightness Preference (`aa 4b 02`).
pub fn query_h2800_brightness_pref() -> Base64HexBytes {
    Base64HexBytes::with_bytes(vec![0xaa, 0x4b, 0x02])
}

/// Query frame for H2800 button indicator LED state (`aa 48`).
pub fn query_h2800_button_indicator() -> Base64HexBytes {
    Base64HexBytes::with_bytes(vec![0xaa, 0x48])
}

/// Query frame for H2800 Motion Mode / mmWave radar config (`aa 47 01`).
pub fn query_h2800_radar_config() -> Base64HexBytes {
    Base64HexBytes::with_bytes(vec![0xaa, 0x47, 0x01])
}

/// Returns the readback query frame (`aa ...`) to send over AWS IoT when the
/// H2800 pushes a settings change ACK that omits the new value.
///
/// When settings are edited in the Govee phone app, the H2800 pushes a
/// zero-payload ACK (`a3 5e 01 ...` for radar/motion edits, `33 48 00 ...` for
/// button indicator, `33 41 00 ...` for power-off memory, `33 4b 00 ...` for
/// ambient brightness preference) without an unsolicited `aa ...` status frame.
/// Responding with the matching `aa ...` query syncs Home Assistant immediately
/// and cannot loop because `aa ...` readbacks never emit `a3 5e` or `33 ...`.
pub fn h2800_change_ack_readback_query(data: &[u8]) -> Option<Base64HexBytes> {
    let Ok(frame): Result<&[u8; 20], _> = data.try_into() else {
        return None;
    };
    match frame {
        [0xa3, 0x5e, 0x01, tail @ .., _xor] if tail.iter().all(|&b| b == 0) => {
            Some(query_h2800_radar_config())
        }
        [0x33, 0x48, 0x00, tail @ .., _xor] if tail.iter().all(|&b| b == 0) => {
            Some(query_h2800_button_indicator())
        }
        [0x33, 0x41, 0x00, tail @ .., _xor] if tail.iter().all(|&b| b == 0) => {
            Some(query_h2800_power_memory())
        }
        [0x33, 0x4b, 0x00, tail @ .., _xor] if tail.iter().all(|&b| b == 0) => {
            Some(query_h2800_brightness_pref())
        }
        _ => None,
    }
}

/// Electrical readings reported by smart plugs with energy monitoring,
/// such as the H5086, as part of their IoT status.
/// The plug doesn't always fill in the checksum, but the packet
/// decoder doesn't verify it anyway.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct NotifyEnergyMonitoring {
    /// Seconds that the plug has been switched on since local midnight.
    /// Like energy, it's reset after a reboot until the plug restores it.
    pub on_time_seconds: BigEndian24,
    /// Energy used since local midnight, in units of 0.1Wh
    pub energy_deciwatt_hours: BigEndian24,
    /// Line voltage in units of 0.01V
    pub voltage_centivolts: BigEndian16,
    /// Load current in units of 0.01A
    pub current_centiamps: BigEndian16,
    /// Active power in units of 0.01W
    pub power_centiwatts: BigEndian24,
    /// Power factor in percent
    pub power_factor_percent: u8,
}

impl NotifyEnergyMonitoring {
    /// The plug sometimes reports a current of zero alongside a power
    /// factor of 255, presumably when it is sampled mid-measurement.
    fn current_is_valid(&self) -> bool {
        self.power_factor_percent <= 100
    }

    pub fn voltage(&self) -> f64 {
        self.voltage_centivolts.0 as f64 / 100.
    }

    pub fn current(&self) -> Option<f64> {
        self.current_is_valid()
            .then(|| self.current_centiamps.0 as f64 / 100.)
    }

    pub fn power(&self) -> f64 {
        self.power_centiwatts.0 as f64 / 100.
    }

    pub fn power_factor(&self) -> Option<u8> {
        self.current_is_valid().then_some(self.power_factor_percent)
    }

    pub fn energy_kwh(&self) -> f64 {
        self.energy_deciwatt_hours.0 as f64 / 10_000.
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum GoveeBlePacket {
    Generic(HexBytes),
    #[allow(unused)] // can remove if/when SetSceneCode::decode has an impl
    SetSceneCode(SetSceneCode),
    SetDevicePower(SetDevicePower),
    SetElementToggle(SetElementToggle),
    NotifyElementState(NotifyElementState),
    NotifyH2800ZoneState(NotifyH2800ZoneState),
    SetGradientToggle(SetGradientToggle),
    NotifyGradientState(NotifyGradientState),
    SetH2800PowerMemory(SetH2800PowerMemory),
    NotifyH2800PowerMemory(NotifyH2800PowerMemory),
    SetH2800BrightnessPref(SetH2800BrightnessPref),
    NotifyH2800BrightnessPref(NotifyH2800BrightnessPref),
    TriggerH2800OneTapAdjust(TriggerH2800OneTapAdjust),
    SetH2800ButtonIndicator(SetH2800ButtonIndicator),
    NotifyH2800ButtonIndicator(NotifyH2800ButtonIndicator),
    SetH2800RadarConfig(SetH2800RadarConfig),
    NotifyH2800RadarConfig(NotifyH2800RadarConfig),
    SetHumidifierNightlight(SetHumidifierNightlightParams),
    NotifyHumidifierMode(NotifyHumidifierMode),
    SetHumidifierMode(SetHumidifierMode),
    NotifyEnergyMonitoring(NotifyEnergyMonitoring),
    NotifyHumidifierAutoMode(HumidifierAutoMode),
    NotifyHumidifierNightlight(NotifyHumidifierNightlightParams),
    NotifyKettleBaseStatus(NotifyKettleBaseStatus),
    NotifyKettleHeatingState(NotifyKettleHeatingState),
    NotifyKettleKeepWarm(NotifyKettleKeepWarm),
}

#[derive(Debug)]
pub struct Base64HexBytes(HexBytes);

impl Base64HexBytes {
    pub fn as_bytes(&self) -> &[u8] {
        &self.0 .0
    }

    pub fn decode_for_sku(&self, sku: &str) -> GoveeBlePacket {
        MGR.decode_for_sku(sku, &self.0 .0)
    }

    pub fn encode_for_sku<T: 'static>(sku: &str, value: &T) -> anyhow::Result<Self> {
        MGR.encode_for_sku(sku, value)
            .map(|bytes| Base64HexBytes(HexBytes(bytes)))
    }

    pub fn base64(&self) -> Vec<String> {
        let mut result = vec![];
        for chunk in self.0 .0.chunks(20) {
            result.push(data_encoding::BASE64.encode(chunk));
        }
        result
    }

    pub fn with_bytes(bytes: Vec<u8>) -> Self {
        Self(HexBytes(finish(bytes)))
    }
}

/// Raw frame that switches an Envisual/DreamView TV backlight (e.g. H6098) into
/// camera "video" / screen-sync mode. Govee's Platform API never advertises this
/// as a toggle capability, so it cannot be discovered or sent via the normal
/// capability path; the frame below was captured from the official app and
/// confirmed on hardware. `finish()` pads to 19 bytes and appends the XOR
/// checksum, yielding the exact 20-byte frame the device accepts.
pub fn video_mode_on_frame() -> Base64HexBytes {
    Base64HexBytes::with_bytes(vec![0x33, 0x05, 0x00, 0x00, 0x08, 0x32, 0x00, 0x02, 0x32])
}

/// Best-effort exit from video mode: there is no captured "video off" frame, so
/// we fall back to setting a solid color (here: the "Experience" mode), which
/// takes the strip out of camera sync. Documented as best-effort in the PR.
pub fn video_mode_off_frame() -> Base64HexBytes {
    Base64HexBytes::with_bytes(vec![0x33, 0x05, 0x15, 0x01, 0x00, 0x00, 0xff, 0x00])
}

impl<'de> Deserialize<'de> for Base64HexBytes {
    fn deserialize<D>(deserializer: D) -> Result<Self, <D as Deserializer<'de>>::Error>
    where
        D: Deserializer<'de>,
    {
        use serde::de::Error as _;
        let encoded = String::deserialize(deserializer)?;
        let decoded = data_encoding::BASE64
            .decode(encoded.as_ref())
            .map_err(|e| D::Error::custom(format!("{e:#}")))?;
        Ok(Self(HexBytes(decoded)))
    }
}

fn calculate_checksum(data: &[u8]) -> u8 {
    let mut checksum: u8 = 0;
    for &b in data {
        checksum ^= b;
    }
    checksum
}

fn finish(mut data: Vec<u8>) -> Vec<u8> {
    let checksum = calculate_checksum(&data);
    data.resize(19, 0);
    data.push(checksum);
    data
}

/// Whether a 0-based segment index can be addressed by the 2-byte bitmask.
/// Larger layouts have to use the Platform API.
pub fn segment_fits_local_bitmask(segment: u32) -> bool {
    segment < 16
}

/// Build the 2-byte little-endian bitmask for 0-based segment indices (`0..16`).
pub fn build_segment_bitmask(segments: &[u32]) -> anyhow::Result<[u8; 2]> {
    if segments.is_empty() {
        anyhow::bail!("at least one segment index is required");
    }
    let mut mask: u16 = 0;
    for &seg in segments {
        if !segment_fits_local_bitmask(seg) {
            anyhow::bail!("segment index {seg} out of range 0..16 for 2-byte bitmask");
        }
        mask |= 1u16 << seg;
    }
    Ok(mask.to_le_bytes())
}

/// Encode a 20-byte `ptReal` segment RGB frame (`0x33 0x05 0x15 0x01`) for Govee Glide Hexa
/// (H6061/H6066), placing the 2-byte little-endian segment bitmask at bytes 9..=10.
pub fn encode_hexa_segment_rgb(
    segments: &[u32],
    r: u8,
    g: u8,
    b: u8,
) -> anyhow::Result<Base64HexBytes> {
    let [mask_lo, mask_hi] = build_segment_bitmask(segments)?;
    Ok(Base64HexBytes::with_bytes(vec![
        0x33, 0x05, 0x15, 0x01, r, g, b, 0x00, 0x00, mask_lo, mask_hi,
    ]))
}

/// Encode a 20-byte `ptReal` segment RGB frame (`0x33 0x05 0x15 0x01`) for Govee Smart Monitor
/// Light Bar (H2800), placing the 2-byte little-endian segment bitmask at bytes 12..=13.
pub fn encode_h2800_segment_rgb(
    segments: &[u32],
    r: u8,
    g: u8,
    b: u8,
) -> anyhow::Result<Base64HexBytes> {
    let [mask_lo, mask_hi] = build_segment_bitmask(segments)?;
    Ok(Base64HexBytes::with_bytes(vec![
        0x33, 0x05, 0x15, 0x01, r, g, b, 0x00, 0x00, 0x00, 0x00, 0x00, mask_lo, mask_hi,
    ]))
}

/// Encode a 20-byte `ptReal` segment brightness frame (`0x33 0x05 0x15 0x02`) for devices using
/// a 2-byte little-endian segment bitmask at bytes 5..=6 (Glide Hexa H6061/H6066 and H2800).
pub fn encode_hexa_segment_brightness(
    segments: &[u32],
    brightness: u8,
) -> anyhow::Result<Base64HexBytes> {
    let [mask_lo, mask_hi] = build_segment_bitmask(segments)?;
    let clamped = brightness.min(100);
    Ok(Base64HexBytes::with_bytes(vec![
        0x33, 0x05, 0x15, 0x02, clamped, mask_lo, mask_hi,
    ]))
}

impl DecodePacketParam for bool {
    fn decode_param<'a>(&mut self, data: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        let mut byte = 0u8;
        let remain = byte.decode_param(data)?;
        *self = itob(&byte);
        Ok(remain)
    }

    fn encode_param(&self, target: &mut Vec<u8>) {
        target.push(btoi(*self));
    }
}

fn btoi(on: bool) -> u8 {
    if on {
        1
    } else {
        0
    }
}

fn itob(i: &u8) -> bool {
    *i != 0
}

impl GoveeBlePacket {}

#[cfg(test)]
mod test {
    use super::*;

    #[test]
    fn packet_manager() {
        assert_eq!(
            MGR.decode_for_sku(
                "H7160",
                &[0x33, 0x05, 0x01, 0x20, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 23]
            ),
            GoveeBlePacket::SetHumidifierMode(SetHumidifierMode {
                mode: 1,
                param: 0x20
            })
        );

        assert_eq!(
            MGR.encode_for_sku(
                "H7160",
                &SetHumidifierMode {
                    mode: 1,
                    param: 0x20
                }
            )
            .unwrap(),
            vec![0x33, 0x05, 0x01, 0x20, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 23]
        );
    }

    fn round_trip<T: 'static + std::fmt::Debug>(sku: &str, value: &T, expect: GoveeBlePacket) {
        let bytes = Base64HexBytes::encode_for_sku(sku, value).unwrap();
        let decoded = bytes.decode_for_sku(sku);
        assert_eq!(decoded, expect);
    }

    /// The element-toggle bytes were captured from the vendor app's own
    /// Tap-to-Run payloads for an H1270, so pin them exactly rather than
    /// only round-tripping them.
    #[test]
    fn h1270_element_toggle_matches_captured_app_packets() {
        let encode = |element, on| {
            Base64HexBytes::encode_for_sku("H1270", &SetElementToggle { element, on })
                .unwrap()
                .base64()
        };
        assert_eq!(encode(0, true), vec!["MzAAAQAAAAAAAAAAAAAAAAAAAAI="]);
        assert_eq!(encode(1, true), vec!["MzABAQAAAAAAAAAAAAAAAAAAAAM="]);

        // ...and the status reply the device sends back, main on / halo off.
        // with_bytes fills in the padding and checksum for us.
        let decoded =
            Base64HexBytes::with_bytes(vec![0xaa, 0x30, 0x01, 0x00]).decode_for_sku("H1270");
        assert_eq!(
            decoded,
            GoveeBlePacket::NotifyElementState(NotifyElementState {
                main: true,
                background: false,
            })
        );
    }

    #[test]
    fn video_mode_on_frame_matches_capture() {
        // The captured 20-byte frame the H6098 accepted (Frida dump from the
        // official app): byte[19]=0x3c is XOR(bytes 0..=18). base64 of that
        // single chunk must match exactly.
        let frame = video_mode_on_frame();
        assert_eq!(
            frame.base64(),
            vec!["MwUAAAgyAAIyAAAAAAAAAAAAADw=".to_string()]
        );
    }

    #[test]
    fn basic_round_trip() {
        round_trip(
            "Generic:Light",
            &SetDevicePower { on: true },
            GoveeBlePacket::SetDevicePower(SetDevicePower { on: true }),
        );
        round_trip(
            "H1270",
            &SetElementToggle {
                element: 1,
                on: false,
            },
            GoveeBlePacket::SetElementToggle(SetElementToggle {
                element: 1,
                on: false,
            }),
        );
        round_trip(
            "H1270",
            &NotifyElementState {
                main: true,
                background: false,
            },
            GoveeBlePacket::NotifyElementState(NotifyElementState {
                main: true,
                background: false,
            }),
        );
        round_trip(
            "H7160",
            &SetHumidifierNightlightParams {
                on: true,
                r: 255,
                g: 69,
                b: 42,
                brightness: 100,
            },
            GoveeBlePacket::SetHumidifierNightlight(SetHumidifierNightlightParams {
                on: true,
                r: 255,
                g: 69,
                b: 42,
                brightness: 100,
            }),
        );
    }

    /// Helper mirroring the hex formatting used by the snapshot tests.
    fn scene_hex(command: &SetSceneCode) -> String {
        let padded = command.encode().unwrap();
        let mut hex = String::new();
        for (idx, b) in padded.iter().enumerate() {
            if idx % 20 == 0 && !hex.is_empty() {
                hex.push('\n');
            } else if !hex.is_empty() {
                hex.push(' ');
            }
            hex.push_str(&format!("{b:02x}"));
        }
        hex
    }

    /// The H6022 (Smart Table Lamp 2) expects the leading 0x41 of the scene
    /// parameters to be replaced by 0x58 0x5a. Sending the generic 0x02 form
    /// is accepted by the device but silently ignored.
    ///
    /// Verified against physical hardware (H6022 firmware reachable over the
    /// LAN API): sending the generic encoding puts the lamp into an off state,
    /// while the encoding below is accepted and applies the scene.
    #[test]
    fn scene_command_h6022() {
        const AURORA_SCENCE_PARAM: &str = "QQD/AGQAAi0AAx8AARoAAP8LFRYgISorLDQ1Nj4/QElKS1VdYGdocnN8fVFkBgAB//8AAAAAIgADFAABD4sA/xchIiwtNjc4Qmhpc3R+f1lkBgAB//8AAAAA";
        const AURORA_SCENE_CODE: u16 = 8481;

        let command = SetSceneCode::new(
            AURORA_SCENE_CODE,
            AURORA_SCENCE_PARAM.to_string(),
            "H6022".to_string(),
        );

        k9::snapshot!(
            scene_hex(&command),
            "
a3 00 01 06 58 5a 00 ff 00 64 00 02 2d 00 03 1f 00 01 1a 15
a3 01 00 00 ff 0b 15 16 20 21 2a 2b 2c 34 35 36 3e 3f 40 0f
a3 02 49 4a 4b 55 5d 60 67 68 72 73 7c 7d 51 64 06 00 01 bc
a3 03 ff ff 00 00 00 00 22 00 03 14 00 01 0f 8b 00 ff 17 f8
a3 04 21 22 2c 2d 36 37 38 42 68 69 73 74 7e 7f 59 64 06 e2
a3 ff 00 01 ff ff 00 00 00 00 00 00 00 00 00 00 00 00 00 5d
33 05 04 21 21 00 00 00 00 00 00 00 00 00 00 00 00 00 00 32
"
        );
    }

    /// A model with no entry in the table keeps the previous generic encoding.
    #[test]
    fn scene_prefix_rules_default_to_generic() {
        let rules = ScenePrefixRules::for_sku("H6199");
        assert_eq!(rules.line_prefix, 0xa3);
        assert_eq!(rules.apply(vec![0x41, 0x99]), vec![0x02, 0x41, 0x99]);
    }

    #[test]
    fn scene_prefix_rules_h607c_keep_type_6_parameters_verbatim() {
        let rules = ScenePrefixRules::for_sku("H607C");
        // Start of the "Forest" parameters from the H607C scene library
        assert_eq!(
            rules.apply(vec![0x0a, 0x03, 0x2d, 0x00]),
            vec![0x0a, 0x03, 0x2d, 0x00]
        );
        // A scene with no parameters still gets the generic prefix
        assert_eq!(rules.apply(vec![]), vec![0x02]);
    }

    #[test]
    fn scene_prefix_rules_h60b0_drop_the_wrapper_header() {
        let rules = ScenePrefixRules::for_sku("H60B0");
        // Start of the "Ocean" parameters from the H60B0 scene library
        assert_eq!(
            rules.apply(vec![0x51, 0x00, 0x6d, 0x0a, 0x03, 0x25]),
            vec![0x0a, 0x03, 0x25]
        );
        // Too short to hold anything after the header: left for the prefixes
        assert_eq!(rules.apply(vec![0x51]), vec![0x02, 0x51]);
        assert_eq!(rules.apply(vec![]), vec![0x02]);
    }

    /// H6022 has two rules; the one matching the actual prefix must win.
    #[test]
    fn scene_prefix_rules_h6022() {
        let rules = ScenePrefixRules::for_sku("H6022");
        assert_eq!(rules.apply(vec![0x41, 0x99]), vec![0x58, 0x5a, 0x99]);
        assert_eq!(rules.apply(vec![0x00, 0x99]), vec![0x04, 0x99]);
        // No rule matches: parameters are passed through untouched.
        assert_eq!(rules.apply(vec![0x7f, 0x99]), vec![0x7f, 0x99]);
    }

    fn decode_base64(sku: &str, b64: &str) -> GoveeBlePacket {
        let bytes = data_encoding::BASE64.decode(b64.as_bytes()).unwrap();
        MGR.decode_for_sku(sku, &bytes)
    }

    #[test]
    fn kettle_heating_state() {
        // Captured from H7170 IoT status reports
        let state =
            |state| GoveeBlePacket::NotifyKettleHeatingState(NotifyKettleHeatingState { state });
        assert_eq!(
            decode_base64("H7170", "qhkAAAAAAAAAAAAAAAAAAAAAALM="),
            state(0)
        );
        assert_eq!(
            decode_base64("H7170", "qhkBAAAAAAAAAAAAAAAAAAAAALI="),
            state(1)
        );
        let warm = decode_base64("H7170", "qhkCAAAAAAAAAAAAAAAAAAAAALE=");
        assert_eq!(warm, state(2));
        match warm {
            GoveeBlePacket::NotifyKettleHeatingState(s) => {
                assert!(s.is_keeping_warm());
                assert_eq!(s.label(), Some("Keeping warm"));
            }
            _ => unreachable!(),
        }
        // The ptReal pushes carry extra bytes and are left undecoded;
        // a status report always follows them.
        assert!(matches!(
            decode_base64("H7170", "qhkENToyNjoxAAAAWHABEJx6AGg="),
            GoveeBlePacket::Generic(_)
        ));
    }

    #[test]
    fn kettle_keep_warm() {
        let decoded = decode_base64("H7170", "qiIBAHhiAAAAAAAAAAAAAAAAAJM=");
        assert_eq!(
            decoded,
            GoveeBlePacket::NotifyKettleKeepWarm(NotifyKettleKeepWarm {
                enabled: 1,
                total_minutes: 120,
                remaining_minutes: 98,
            })
        );
    }

    #[test]
    fn kettle_base_status() {
        // Captured from an H7170 IoT status report
        let kettle =
            |status| GoveeBlePacket::NotifyKettleBaseStatus(NotifyKettleBaseStatus { status });
        // on the base
        assert_eq!(
            decode_base64("H7170", "qhcAAAAAAAAAAAAAAAAAAAAAAL0="),
            kettle(0)
        );
        // boil-dry: heating interrupted, out of water
        let dry = decode_base64("H7170", "qhcAAQAAAAAAAAAAAAAAAAAAALw=");
        assert_eq!(dry, kettle(1));
        match dry {
            GoveeBlePacket::NotifyKettleBaseStatus(s) => {
                assert!(s.is_out_of_water());
                assert!(s.is_on_base());
            }
            _ => unreachable!(),
        }
        // lifted off the base
        assert_eq!(
            decode_base64("H7170", "qhcAAgAAAAAAAAAAAAAAAAAAAL8="),
            kettle(2)
        );
        // Not decoded for unrelated devices
        assert!(matches!(
            decode_base64("H7160", "qhcAAQAAAAAAAAAAAAAAAAAAALw="),
            GoveeBlePacket::Generic(_)
        ));
    }

    #[test]
    fn energy_monitoring() {
        // Captured from an H5086 with a laptop charger attached
        let GoveeBlePacket::NotifyEnergyMonitoring(report) =
            decode_base64("H5086", "qhkAE3gAACgwMAA9ABEOOgAAAAA=")
        else {
            panic!("expected NotifyEnergyMonitoring");
        };
        assert_eq!(
            report,
            NotifyEnergyMonitoring {
                on_time_seconds: BigEndian24(4984),
                energy_deciwatt_hours: BigEndian24(40),
                voltage_centivolts: BigEndian16(12336),
                current_centiamps: BigEndian16(61),
                power_centiwatts: BigEndian24(4366),
                power_factor_percent: 58,
            }
        );
        assert_eq!(report.voltage(), 123.36);
        assert_eq!(report.current(), Some(0.61));
        assert_eq!(report.power(), 43.66);
        assert_eq!(report.power_factor(), Some(58));
        assert_eq!(report.energy_kwh(), 0.004);

        // Captured with nothing attached; this one has a checksum
        assert_eq!(
            decode_base64("H5086", "qhkAD/QAAAAwxwAAAAAAAAAAAL8="),
            GoveeBlePacket::NotifyEnergyMonitoring(NotifyEnergyMonitoring {
                on_time_seconds: BigEndian24(4084),
                voltage_centivolts: BigEndian16(12487),
                ..Default::default()
            })
        );

        // Captured mid-measurement: zero current with a power factor of 255
        let GoveeBlePacket::NotifyEnergyMonitoring(report) =
            decode_base64("H5086", "qhkAGkUAAKgwsgAAAAkL/wAAAAA=")
        else {
            panic!("expected NotifyEnergyMonitoring");
        };
        assert_eq!(report.power(), 23.15);
        assert_eq!(report.current(), None);
        assert_eq!(report.power_factor(), None);

        round_trip(
            "H5086",
            &report,
            GoveeBlePacket::NotifyEnergyMonitoring(report),
        );

        // Other packets from the same status message are left alone
        assert!(matches!(
            decode_base64("H5086", "qhcAAAAAAAAAAAAAAAAAAAAAAL0="),
            GoveeBlePacket::Generic(_)
        ));
        // and other devices don't decode this packet
        assert!(matches!(
            decode_base64("H5080", "qhkAE3gAACgwMAA9ABEOOgAAAAA="),
            GoveeBlePacket::Generic(_)
        ));
    }

    #[test]
    fn scene_command() {
        const FOREST_SCENCE_PARAM: &str = "AyYAAQAKAgH/GQG0CgoCyBQF//8AAP//////AP//lP8AFAGWAAAAACMAAg8FAgH/FAH7AAAB+goEBP8AtP8AR///4/8AAAAAAAAAABoAAAABAgH/BQHIFBQC7hQBAP8AAAAAAAAAAA==";
        const FOREST_SCENE_CODE: u16 = 212;

        let command = SetSceneCode::new(
            FOREST_SCENE_CODE,
            FOREST_SCENCE_PARAM.to_string(),
            "H6199".to_string(),
        );

        let padded = command.encode().unwrap();

        println!("data is:");
        let mut hex = String::new();
        for (idx, b) in padded.iter().enumerate() {
            if idx % 20 == 0 && !hex.is_empty() {
                hex.push('\n');
            } else if !hex.is_empty() {
                hex.push(' ');
            }
            hex.push_str(&format!("{b:02x}"));
        }
        println!("{hex}");

        k9::snapshot!(
            hex,
            "
a3 00 01 07 02 03 26 00 01 00 0a 02 01 ff 19 01 b4 0a 0a d9
a3 01 02 c8 14 05 ff ff 00 00 ff ff ff ff ff 00 ff ff 94 12
a3 02 ff 00 14 01 96 00 00 00 00 23 00 02 0f 05 02 01 ff 0a
a3 03 14 01 fb 00 00 01 fa 0a 04 04 ff 00 b4 ff 00 47 ff b3
a3 04 ff e3 ff 00 00 00 00 00 00 00 00 1a 00 00 00 01 02 5d
a3 05 01 ff 05 01 c8 14 14 02 ee 14 01 00 ff 00 00 00 00 92
a3 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5c
33 05 04 d4 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 e6
"
        );
    }

    fn hex_lines(bytes: &[u8]) -> String {
        let mut hex = String::new();
        for (idx, b) in bytes.iter().enumerate() {
            if idx % 20 == 0 && !hex.is_empty() {
                hex.push('\n');
            } else if !hex.is_empty() {
                hex.push(' ');
            }
            hex.push_str(&format!("{b:02x}"));
        }
        hex
    }

    /// Golden frames generated by the Python reference implementation the
    /// protocol was reverse-engineered with (verified live on H607C):
    /// profile 0x72 (H607C "Rhythm"), a four-colour palette, sensitivity 99.
    #[test]
    fn music_palette_four_colours() {
        let command = SetMusicPalette {
            profile: 0x72,
            colors: vec![
                [0xff, 0x7a, 0x00],
                [0x14, 0x00, 0xc8],
                [0x4a, 0x00, 0xe0],
                [0xff, 0xc2, 0x4a],
            ],
            sensitivity: 99,
        };

        k9::snapshot!(
            hex_lines(&command.encode().unwrap()),
            "
a3 00 01 02 41 72 04 ff 7a 00 14 00 c8 4a 00 e0 ff c2 4a 13
a3 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5c
33 05 13 72 63 00 00 00 00 00 00 00 00 00 00 00 00 00 00 34
"
        );
    }

    /// Seven colours is the classic-dialect maximum: 21 palette bytes,
    /// split 12 into the first fragment and 9 into the `a3 ff` tail.
    #[test]
    fn music_palette_seven_colours_spills_into_tail() {
        let command = SetMusicPalette {
            profile: 0x33,
            colors: (1..=7u8).map(|i| [i, 2 * i, 3 * i]).collect(),
            sensitivity: 100,
        };

        k9::snapshot!(
            hex_lines(&command.encode().unwrap()),
            "
a3 00 01 02 41 33 07 01 02 03 02 04 06 03 06 09 04 08 0c d9
a3 ff 05 0a 0f 06 0c 12 07 0e 15 00 00 00 00 00 00 00 00 58
33 05 13 33 64 00 00 00 00 00 00 00 00 00 00 00 00 00 00 72
"
        );
    }

    #[test]
    fn music_palette_rejects_bad_input() {
        let base = SetMusicPalette {
            profile: 0x72,
            colors: vec![[255, 0, 0]],
            sensitivity: 99,
        };

        let empty = SetMusicPalette {
            colors: vec![],
            ..base.clone()
        };
        assert!(empty.encode().is_err());

        let too_many = SetMusicPalette {
            colors: vec![[0, 0, 0]; 8],
            ..base.clone()
        };
        assert!(too_many.encode().is_err());

        let over_range = SetMusicPalette {
            sensitivity: 101,
            ..base
        };
        assert!(over_range.encode().is_err());
    }

    /// Golden frames for the fragmented dialect. Every expected line below
    /// is copied from the Python reference implementation's test-suite,
    /// where it reproduces either an app capture replayed to the light or
    /// a write the light acknowledged and read back; none was derived from
    /// this encoder.
    mod fragmented {
        use super::*;

        const RED: [u8; 3] = [0xff, 0x00, 0x00];
        const GREEN: [u8; 3] = [0x00, 0xff, 0x00];
        const BLUE: [u8; 3] = [0x00, 0x00, 0xff];
        const ORANGE: [u8; 3] = [0xff, 0x7f, 0x00];
        const YELLOW: [u8; 3] = [0xff, 0xff, 0x00];
        const WHITE: [u8; 3] = [0xff, 0xff, 0xff];
        const CYAN: [u8; 3] = [0x00, 0xff, 0xff];
        const PURPLE: [u8; 3] = [0x83, 0x38, 0xec];

        fn h7025(profile: u8, colors: &[[u8; 3]], tail: &[u8], brightness: u8) -> String {
            let command = SetMusicPaletteFragmented {
                profile,
                colors: colors.to_vec(),
                tail: tail.to_vec(),
                tail_max: 8,
                brightness,
                sensitivity: 0x63,
            };
            hex_lines(&command.encode().unwrap())
        }

        fn seventeen(profile: u8, colors: &[[u8; 3]], tail: &[u8], brightness: u8) -> String {
            let command = SetMusicPaletteFragmented {
                profile,
                colors: colors.to_vec(),
                tail: tail.to_vec(),
                tail_max: 17,
                brightness,
                sensitivity: 0x63,
            };
            hex_lines(&command.encode().unwrap())
        }

        /// H7025 app capture: Hopping, one purple colour, background off
        /// (`01 01 01` with relative brightness 3), brightness 70.
        #[test]
        fn h7025_hopping_one_colour_matches_the_app_capture() {
            k9::snapshot!(
                h7025(0x48, &[PURPLE], &[0x01, 0x01, 0x01, 0x03], 0x46),
                "
33 04 46 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 71
a3 00 01 02 41 48 01 83 38 ec 01 01 01 03 00 00 00 00 00 fd
a3 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5c
33 05 13 48 63 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0e
"
            );
        }

        /// H7025 app capture: Hopping with eight colours and an orange
        /// background does not fit two fragments. The app announces three
        /// (`01 03`) and opens an `a3 01`; the light accepted the replay.
        #[test]
        fn h7025_eight_colours_open_an_intermediate_fragment() {
            k9::snapshot!(
                h7025(
                    0x48,
                    &[PURPLE, RED, ORANGE, YELLOW, WHITE, CYAN, BLUE, GREEN],
                    &[0xf1, 0x73, 0x00, 0x03],
                    0x37
                ),
                "
33 04 37 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00
a3 00 01 03 41 48 08 83 38 ec ff 00 00 ff 7f 00 ff ff 00 88
a3 01 ff ff ff 00 ff ff 00 00 ff 00 ff 00 f1 73 00 03 00 dc
a3 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5c
33 05 13 48 63 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0e
"
            );
        }

        /// H7025 app capture: Piano Keys with five colours. The fifth
        /// colour plus the five-byte tail fill the `a3 ff` to exactly
        /// the app's eight-byte quota, so no intermediate fragment opens.
        #[test]
        fn h7025_piano_keys_fills_the_final_fragment() {
            k9::snapshot!(
                h7025(
                    0x34,
                    &[RED, ORANGE, YELLOW, GREEN, BLUE],
                    &[0x00, 0x05, 0x0a, 0x04, 0x04],
                    0x3c
                ),
                "
33 04 3c 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0b
a3 00 01 02 41 34 05 ff 00 00 ff 7f 00 ff ff 00 00 ff 00 50
a3 ff 00 00 ff 00 05 0a 04 04 00 00 00 00 00 00 00 00 00 ac
33 05 13 34 63 00 00 00 00 00 00 00 00 00 00 00 00 00 00 72
"
            );
        }

        /// H7025 app capture: Star with three colours and a blue
        /// background. The background's brightness byte spills into
        /// `a3 ff` on its own.
        #[test]
        fn h7025_star_with_background_spills_one_byte() {
            let command = SetMusicPaletteFragmented {
                profile: 0x98,
                colors: vec![RED, ORANGE, [0xff, 0x00, 0x6e]],
                tail: vec![0x00, 0x00, 0xff, 0x03],
                tail_max: 8,
                brightness: 0x3c,
                sensitivity: 0x5f,
            };
            k9::snapshot!(
                hex_lines(&command.encode().unwrap()),
                "
33 04 3c 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0b
a3 00 01 02 41 98 03 ff 00 00 ff 7f 00 ff 00 6e 00 00 ff 6b
a3 ff 03 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5f
33 05 13 98 5f 00 00 00 00 00 00 00 00 00 00 00 00 00 00 e2
"
            );
        }

        /// H61E5 write the strip acknowledged, read back and the owner
        /// confirmed by eye: Hopping in red, green and blue over a yellow
        /// background. The nine-byte tail spills into `a3 ff` without
        /// opening an `a3 01`, because this family takes 17 bytes there.
        #[test]
        fn h61e5_hopping_spills_nine_bytes_without_a_middle_fragment() {
            k9::snapshot!(
                seventeen(
                    0x33,
                    &[RED, GREEN, BLUE],
                    &[0xff, 0xff, 0x00, 0x19, 0x62, 0x01, 0x03, 0x05, 0x0f],
                    0x3c
                ),
                "
33 04 3c 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0b
a3 00 01 02 41 33 03 ff 00 00 00 ff 00 00 00 ff ff ff 00 2e
a3 ff 19 62 01 03 05 0f 00 00 00 00 00 00 00 00 00 00 00 2f
33 05 13 33 63 00 00 00 00 00 00 00 00 00 00 00 00 00 00 75
"
            );
        }

        /// H61E5 write the strip acknowledged and read back: Piano Keys.
        #[test]
        fn h61e5_piano_keys_matches_the_accepted_write() {
            k9::snapshot!(
                seventeen(
                    0x34,
                    &[RED, GREEN, BLUE],
                    &[0x00, 0x05, 0x23, 0x01, 0x02],
                    0x3c
                ),
                "
33 04 3c 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0b
a3 00 01 02 41 34 03 ff 00 00 00 ff 00 00 00 ff 00 05 23 0f
a3 ff 01 02 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5f
33 05 13 34 63 00 00 00 00 00 00 00 00 00 00 00 00 00 00 72
"
            );
        }

        /// H8057 write the flood lights acknowledged and read back: Waves
        /// in blue and cyan, no tail, brightness 100.
        #[test]
        fn h8057_waves_matches_the_accepted_write() {
            k9::snapshot!(
                seventeen(0x49, &[BLUE, CYAN], &[], 100),
                "
33 04 64 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 53
a3 00 01 02 41 49 02 00 00 ff 00 ff ff 00 00 00 00 00 00 55
a3 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5c
33 05 13 49 63 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0f
"
            );
        }

        /// Nine bytes left after the first fragment open an `a3 01` under
        /// the H7025's quota of 8 and go straight into `a3 ff` under 17.
        #[test]
        fn tail_max_decides_whether_a_middle_fragment_opens() {
            let frames = |tail_max| {
                SetMusicPaletteFragmented {
                    profile: 0x33,
                    colors: vec![[1, 1, 1]; 4],
                    tail: vec![0; 9],
                    tail_max,
                    brightness: 100,
                    sensitivity: 99,
                }
                .encode()
                .unwrap()
                .len()
                    / 20
            };
            assert_eq!(frames(8), 5);
            assert_eq!(frames(17), 4);
        }

        #[test]
        fn fragmented_rejects_bad_input() {
            let base = SetMusicPaletteFragmented {
                profile: 0x48,
                colors: vec![RED],
                tail: vec![],
                tail_max: 8,
                brightness: 100,
                sensitivity: 99,
            };
            assert!(base.encode().is_ok());

            let empty = SetMusicPaletteFragmented {
                colors: vec![],
                ..base.clone()
            };
            assert!(empty.encode().is_err());

            let too_many = SetMusicPaletteFragmented {
                colors: vec![RED; 9],
                ..base.clone()
            };
            assert!(too_many.encode().is_err());

            let over_range = SetMusicPaletteFragmented {
                sensitivity: 101,
                ..base.clone()
            };
            assert!(over_range.encode().is_err());

            let dark = SetMusicPaletteFragmented {
                brightness: 0,
                ..base.clone()
            };
            assert!(dark.encode().is_err());

            let no_tail_room = SetMusicPaletteFragmented {
                tail_max: 0,
                ..base
            };
            assert!(no_tail_room.encode().is_err());
        }

        /// H7025 app capture: Rhythm in red with the Soft switch on.
        #[test]
        fn h7025_rhythm_inline_matches_the_app_capture() {
            let command = SetMusicInline {
                profile: 0x03,
                color: RED,
                calm: true,
                brightness: 100,
                sensitivity: 0x63,
            };
            k9::snapshot!(
                hex_lines(&command.encode().unwrap()),
                "
33 04 64 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 53
33 05 13 03 63 01 01 ff 00 00 00 00 00 00 00 00 00 00 00 ba
"
            );
        }

        /// H61E5 write the strip read back: Spectrum in green, Dynamic.
        #[test]
        fn h61e5_spectrum_inline_matches_the_accepted_write() {
            let command = SetMusicInline {
                profile: 0x04,
                color: GREEN,
                calm: false,
                brightness: 0x3c,
                sensitivity: 0x63,
            };
            k9::snapshot!(
                hex_lines(&command.encode().unwrap()),
                "
33 04 3c 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 0b
33 05 13 04 63 00 01 00 ff 00 00 00 00 00 00 00 00 00 00 bc
"
            );
        }

        #[test]
        fn fragmented_and_inline_are_registered_for_generic_lights() {
            let palette = SetMusicPaletteFragmented {
                profile: 0x49,
                colors: vec![BLUE, CYAN],
                tail: vec![],
                tail_max: 17,
                brightness: 100,
                sensitivity: 99,
            };
            let encoded = Base64HexBytes::encode_for_sku("Generic:Light", &palette).unwrap();
            assert_eq!(encoded.base64().len(), 4);

            let inline = SetMusicInline {
                profile: 0x03,
                color: RED,
                calm: false,
                brightness: 100,
                sensitivity: 99,
            };
            let encoded = Base64HexBytes::encode_for_sku("Generic:Light", &inline).unwrap();
            assert_eq!(encoded.base64().len(), 2);
        }
    }

    #[test]
    fn music_palette_is_registered_for_generic_lights() {
        let command = SetMusicPalette {
            profile: 0x72,
            colors: vec![[255, 0, 0]],
            sensitivity: 99,
        };
        let encoded = Base64HexBytes::encode_for_sku("Generic:Light", &command).unwrap();
        // Three 20-byte frames, base64() splits them per frame for ptReal
        assert_eq!(encoded.base64().len(), 3);
    }

    #[test]
    fn hexa_segment_rgb_vectors() {
        // H6061 ptReal vectors (0-based segment indices)
        // Panel 1 (seg 0) Red
        assert_eq!(
            encode_hexa_segment_rgb(&[0], 255, 0, 0).unwrap().base64(),
            vec!["MwUVAf8AAAAAAQAAAAAAAAAAANw="]
        );
        // Panel 4 (seg 3) Yellow
        assert_eq!(
            encode_hexa_segment_rgb(&[3], 255, 255, 0).unwrap().base64(),
            vec!["MwUVAf//AAAACAAAAAAAAAAAACo="]
        );
        // Panel 5 (seg 4) Cyan
        assert_eq!(
            encode_hexa_segment_rgb(&[4], 0, 255, 255).unwrap().base64(),
            vec!["MwUVAQD//wAAEAAAAAAAAAAAADI="]
        );
        // Panel 6 (seg 5) Magenta
        assert_eq!(
            encode_hexa_segment_rgb(&[5], 255, 0, 255).unwrap().base64(),
            vec!["MwUVAf8A/wAAIAAAAAAAAAAAAAI="]
        );
        // Panel 6 (seg 5) Off rgb=(0,0,0)
        assert_eq!(
            encode_hexa_segment_rgb(&[5], 0, 0, 0).unwrap().base64(),
            vec!["MwUVAQAAAAAAIAAAAAAAAAAAAAI="]
        );
        // Panel 9 (seg 8) Red (high bitmask byte 10 = 0x01)
        assert_eq!(
            encode_hexa_segment_rgb(&[8], 255, 0, 0).unwrap().base64(),
            vec!["MwUVAf8AAAAAAAEAAAAAAAAAANw="]
        );
        // Panel 10 (seg 9) Blue (high bitmask byte 10 = 0x02)
        assert_eq!(
            encode_hexa_segment_rgb(&[9], 0, 0, 255).unwrap().base64(),
            vec!["MwUVAQAA/wAAAAIAAAAAAAAAAN8="]
        );
    }

    #[test]
    fn hexa_segment_brightness_vectors() {
        // Panel 1 (seg 0) 100%
        assert_eq!(
            encode_hexa_segment_brightness(&[0], 100).unwrap().base64(),
            vec!["MwUVAmQBAAAAAAAAAAAAAAAAAEQ="]
        );
        // Panels 4,5,6 (segs 3,4,5) 100%
        assert_eq!(
            encode_hexa_segment_brightness(&[3, 4, 5], 100)
                .unwrap()
                .base64(),
            vec!["MwUVAmQ4AAAAAAAAAAAAAAAAAH0="]
        );
        // Panels 9,10 (segs 8,9) 100%
        assert_eq!(
            encode_hexa_segment_brightness(&[8, 9], 100)
                .unwrap()
                .base64(),
            vec!["MwUVAmQAAwAAAAAAAAAAAAAAAEY="]
        );
        // Panel 4 (seg 3) 10%
        assert_eq!(
            encode_hexa_segment_brightness(&[3], 10).unwrap().base64(),
            vec!["MwUVAgoIAAAAAAAAAAAAAAAAACM="]
        );
        // Panel 5 (seg 4) 0%
        assert_eq!(
            encode_hexa_segment_brightness(&[4], 0).unwrap().base64(),
            vec!["MwUVAgAQAAAAAAAAAAAAAAAAADE="]
        );
        // Clamping > 100 to 100
        assert_eq!(
            encode_hexa_segment_brightness(&[0], 250).unwrap().base64(),
            vec!["MwUVAmQBAAAAAAAAAAAAAAAAAEQ="]
        );
    }

    #[test]
    fn hexa_segment_validation() {
        assert!(encode_hexa_segment_rgb(&[], 255, 0, 0).is_err());
        assert!(encode_hexa_segment_rgb(&[16], 255, 0, 0).is_err());
        assert!(encode_hexa_segment_brightness(&[], 100).is_err());
        assert!(encode_hexa_segment_brightness(&[16], 100).is_err());
    }

    #[test]
    fn h2800_segment_rgb_and_brightness_vectors() {
        // Hardware-verified H2800 ptReal frames (bitmask at bytes 12..=13 for RGB,
        // bytes 5..=6 for brightness).
        let seg0 = encode_h2800_segment_rgb(&[0], 0x12, 0x34, 0x56).unwrap();
        assert_eq!(
            seg0.0 .0,
            vec![
                0x33, 0x05, 0x15, 0x01, 0x12, 0x34, 0x56, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00,
                0x00, 0x00, 0x00, 0x00, 0x00, 0x53,
            ]
        );

        let seg8 = encode_h2800_segment_rgb(&[8], 0xff, 0x00, 0x00).unwrap();
        assert_eq!(
            seg8.0 .0,
            vec![
                0x33, 0x05, 0x15, 0x01, 0xff, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01,
                0x00, 0x00, 0x00, 0x00, 0x00, 0xdc,
            ]
        );

        let all_black = encode_h2800_segment_rgb(&(0..16).collect::<Vec<_>>(), 0, 0, 0).unwrap();
        assert_eq!(
            all_black.0 .0,
            vec![
                0x33, 0x05, 0x15, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff, 0xff,
                0x00, 0x00, 0x00, 0x00, 0x00, 0x22,
            ]
        );

        let seg0_bri = encode_hexa_segment_brightness(&[0], 42).unwrap();
        assert_eq!(
            seg0_bri.0 .0,
            vec![
                0x33, 0x05, 0x15, 0x02, 0x2a, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
                0x00, 0x00, 0x00, 0x00, 0x00, 0x0a,
            ]
        );

        assert!(encode_h2800_segment_rgb(&[], 255, 0, 0).is_err());
        assert!(encode_h2800_segment_rgb(&[16], 255, 0, 0).is_err());
    }

    #[test]
    fn h2800_zone_and_gradient_packets_match_captures() {
        // Write zone toggles: 33 36 <0|1|2> <0|1>
        let encode_zone = |element, on| {
            Base64HexBytes::encode_for_sku("H2800", &SetElementToggle { element, on })
                .unwrap()
                .0
                 .0
        };
        assert_eq!(
            encode_zone(0, true),
            vec![0x33, 0x36, 0x00, 0x01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x04]
        );
        assert_eq!(
            encode_zone(1, false),
            vec![0x33, 0x36, 0x01, 0x00, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x04]
        );
        assert_eq!(
            encode_zone(2, true),
            vec![0x33, 0x36, 0x02, 0x01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x06]
        );

        // Captured H2800 IoT status frames: aa 36 <ambient> <wall_wash> <desk>
        assert_eq!(
            decode_base64("H2800", "qjYBAQEAAAAAAAAAAAAAAAAAAJ0="),
            GoveeBlePacket::NotifyH2800ZoneState(NotifyH2800ZoneState {
                ambient: true,
                wall_wash: true,
                desk: true,
            })
        );
        assert_eq!(
            decode_base64("H2800", "qjYBAAEAAAAAAAAAAAAAAAAAAJw="),
            GoveeBlePacket::NotifyH2800ZoneState(NotifyH2800ZoneState {
                ambient: true,
                wall_wash: false,
                desk: true,
            })
        );
        assert_eq!(
            decode_base64("H2800", "qjYBAAAAAAAAAAAAAAAAAAAAAJ0="),
            GoveeBlePacket::NotifyH2800ZoneState(NotifyH2800ZoneState {
                ambient: true,
                wall_wash: false,
                desk: false,
            })
        );

        // Write gradient toggle: 33 a3 <0|1>
        let grad_on = Base64HexBytes::encode_for_sku("H2800", &SetGradientToggle { on: true })
            .unwrap()
            .0
             .0;
        assert_eq!(
            grad_on,
            vec![0x33, 0xa3, 0x01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x91]
        );

        // Captured H2800 gradient status with non-zero Kelvin bytes (0x0bb8 = 3000K)
        assert_eq!(
            decode_base64("H2800", "qgUVAQu4AAAAAAAAAAAAAAAAAAg="),
            GoveeBlePacket::NotifyGradientState(NotifyGradientState { on: true })
        );
        // And with zero Kelvin bytes (RGB mode)
        assert_eq!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x05, 0x15, 0x00]).decode_for_sku("H2800"),
            GoveeBlePacket::NotifyGradientState(NotifyGradientState { on: false })
        );
        // Direct gradient readback `aa a3 <0|1>`
        assert_eq!(
            Base64HexBytes::with_bytes(vec![0xaa, 0xa3, 0x01]).decode_for_sku("H2800"),
            GoveeBlePacket::NotifyGradientState(NotifyGradientState { on: true })
        );
        assert_eq!(
            Base64HexBytes::with_bytes(vec![0xaa, 0xa3, 0x00]).decode_for_sku("H2800"),
            GoveeBlePacket::NotifyGradientState(NotifyGradientState { on: false })
        );
        // Malformed / unrelated `aa 05 15` frames (invalid boolean, non-zero tail
        // past the Kelvin field, or truncated length) must fall back to Generic.
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x05, 0x15, 0x02]).decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x05, 0x15, 0x01, 0x0b, 0xb8, 0x01])
                .decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes(HexBytes(vec![0xaa, 0x05, 0x15, 0x01])).decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));

        // H1270 remains isolated on 0x30
        assert_eq!(
            Base64HexBytes::encode_for_sku(
                "H1270",
                &SetElementToggle {
                    element: 0,
                    on: true,
                }
            )
            .unwrap()
            .base64(),
            vec!["MzAAAQAAAAAAAAAAAAAAAAAAAAI="]
        );
    }

    #[test]
    fn h2800_power_memory_and_ambient_calibration_packets_match_captures() {
        // Power-Off Memory write & captured status decode (mode 2 = stay off)
        let mem_write = Base64HexBytes::encode_for_sku("H2800", &SetH2800PowerMemory { mode: 2 })
            .unwrap()
            .0
             .0;
        assert_eq!(
            mem_write,
            vec![0x33, 0x41, 0x02, 0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x72]
        );
        assert_eq!(
            decode_base64("H2800", "qkECAgAAAAAAAAAAAAAAAAAAAOs="),
            GoveeBlePacket::NotifyH2800PowerMemory(NotifyH2800PowerMemory { mode: 2 })
        );

        // Ambient Brightness Preference write & both captured status forms
        let pref_write =
            Base64HexBytes::encode_for_sku("H2800", &SetH2800BrightnessPref { pref: 50 })
                .unwrap()
                .0
                 .0;
        assert_eq!(
            pref_write,
            vec![0x33, 0x4b, 0x02, 0x32, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x48]
        );
        assert_eq!(
            decode_base64("H2800", "qksBAQIBAAAAAAAAAAAAAAAAAOI="),
            GoveeBlePacket::NotifyH2800BrightnessPref(NotifyH2800BrightnessPref { pref: 1 })
        );
        assert_eq!(
            decode_base64("H2800", "qksCAQAAAAAAAAAAAAAAAAAAAOI="),
            GoveeBlePacket::NotifyH2800BrightnessPref(NotifyH2800BrightnessPref { pref: 1 })
        );
        // Reject wrong byte 3, out-of-range preference (0 or >100), non-zero tail, or truncated slice.
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x4b, 0x01, 0x00, 0x02, 50])
                .decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x4b, 0x02, 0]).decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x4b, 0x02, 101]).decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes(HexBytes(vec![0xaa, 0x4b, 0x02, 50])).decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        // Unrelated `aa 4b 01 01 00 00` must remain Generic
        assert!(matches!(
            decode_base64("H2800", "qksBAQAAAAAAAAAAAAAAAAAAAOE="),
            GoveeBlePacket::Generic(_)
        ));

        // One-Tap Adjust trigger: 33 4b 03 01 ... 7a
        let onetap = Base64HexBytes::encode_for_sku("H2800", &TriggerH2800OneTapAdjust {})
            .unwrap()
            .0
             .0;
        assert_eq!(
            onetap,
            vec![0x33, 0x4b, 0x03, 0x01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x7a]
        );
    }

    #[test]
    fn h2800_button_indicator_and_radar_packets_match_captures() {
        // Button Indicator write & captured IoT status
        let led_on = Base64HexBytes::encode_for_sku("H2800", &SetH2800ButtonIndicator { on: true })
            .unwrap()
            .0
             .0;
        assert_eq!(
            led_on,
            vec![0x33, 0x48, 0x01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x7a]
        );
        assert_eq!(
            decode_base64("H2800", "qkgBAAAAAAAAAAAAAAAAAAAAAOM="),
            GoveeBlePacket::NotifyH2800ButtonIndicator(NotifyH2800ButtonIndicator { on: true })
        );

        // Captured H2800 radar config readbacks (enabled=1 and enabled=0, 30s delay, 80cm)
        let expected_on = H2800RadarConfig {
            enabled: true,
            start_hour: 0,
            start_minute: 0,
            duration_hours: 23,
            duration_minutes: 59,
            days_mask: 0xff,
            distance_code: H2800RadarConfig::DISTANCE_80CM,
            delay_seconds: 30,
            ..H2800RadarConfig::default()
        };
        assert_eq!(
            decode_base64("H2800", "qkcBAAAAAAABAAAXO/8AAh4AACI="),
            GoveeBlePacket::NotifyH2800RadarConfig(NotifyH2800RadarConfig(expected_on))
        );

        let expected_off = H2800RadarConfig {
            enabled: false,
            ..expected_on
        };
        assert_eq!(
            decode_base64("H2800", "qkcBAAAAAAAAAAAXO/8AAh4AACM="),
            GoveeBlePacket::NotifyH2800RadarConfig(NotifyH2800RadarConfig(expected_off))
        );

        // Live hardware frame from another H2800 unit with non-zero opaque bytes
        // (byte 6 = 0x01, byte 14 = 0x05) and days_mask = 0x00 must decode and
        // preserve all opaque bytes unchanged across mutations.
        let unit2_bytes = vec![
            0xaa, 0x47, 0x01, 0x00, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x17, 0x3b, 0x00,
            0x05, 0x02, 0x78, 0x00, 0x00, 0xbf,
        ];
        let unit2_expected = H2800RadarConfig {
            reserved_head: [0x00, 0x00, 0x00, 0x01, 0x00],
            enabled: true,
            start_hour: 0,
            start_minute: 0,
            duration_hours: 23,
            duration_minutes: 59,
            days_mask: 0x00,
            reserved_mid: 0x05,
            distance_code: H2800RadarConfig::DISTANCE_80CM,
            delay_seconds: 120,
            reserved_tail: 0x00,
        };
        assert_eq!(
            Base64HexBytes(HexBytes(unit2_bytes)).decode_for_sku("H2800"),
            GoveeBlePacket::NotifyH2800RadarConfig(NotifyH2800RadarConfig(unit2_expected))
        );
        let unit2_mutated = H2800RadarConfig {
            distance_code: H2800RadarConfig::DISTANCE_150CM,
            ..unit2_expected
        };
        let unit2_write =
            Base64HexBytes::encode_for_sku("H2800", &SetH2800RadarConfig(unit2_mutated)).unwrap();
        assert_eq!(unit2_write.0 .0[3..8], [0x00, 0x00, 0x00, 0x01, 0x00]);
        assert_eq!(unit2_write.0 .0[13..16], [0x00, 0x05, 0x03]);
        assert_eq!(
            unit2_write.decode_for_sku("H2800"),
            GoveeBlePacket::SetH2800RadarConfig(SetH2800RadarConfig(unit2_mutated))
        );

        // Encode 900s (0x0384 -> LE 0x84, 0x03) and 1.5m (code 3), then round-trip
        let custom = H2800RadarConfig {
            enabled: true,
            start_hour: 8,
            start_minute: 30,
            duration_hours: 10,
            duration_minutes: 15,
            days_mask: 0x9f,
            distance_code: H2800RadarConfig::DISTANCE_150CM,
            delay_seconds: 900,
            ..H2800RadarConfig::default()
        };
        let encoded =
            Base64HexBytes::encode_for_sku("H2800", &SetH2800RadarConfig(custom)).unwrap();
        assert_eq!(encoded.0 .0[0..3], [0x33, 0x47, 0x01]);
        assert_eq!(encoded.0 .0[15..18], [0x03, 0x84, 0x03]);
        assert_eq!(
            encoded.decode_for_sku("H2800"),
            GoveeBlePacket::SetH2800RadarConfig(SetH2800RadarConfig(custom))
        );

        // Sub-page 0 (`aa 47 00`), echoed ACK (`33 47 00`), invalid enabled flag,
        // and out-of-range schedule hours must remain Generic.
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x47, 0x00]).decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0x33, 0x47, 0x00]).decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x47, 0x01, 0, 0, 0, 0, 0, 2])
                .decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));
        assert!(matches!(
            Base64HexBytes::with_bytes(vec![0xaa, 0x47, 0x01, 0, 0, 0, 0, 0, 1, 25])
                .decode_for_sku("H2800"),
            GoveeBlePacket::Generic(_)
        ));

        // Phone-app settings change ACKs map to their readback queries, while
        // `aa ...` readback replies never trigger another query (no loop).
        let radar_ack = [
            0xa3, 0x5e, 0x01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xfc,
        ];
        assert_eq!(
            h2800_change_ack_readback_query(&radar_ack).map(|q| q.base64()),
            Some(query_h2800_radar_config().base64())
        );
        assert_eq!(
            h2800_change_ack_readback_query(
                Base64HexBytes::with_bytes(vec![0x33, 0x48, 0x00]).as_bytes()
            )
            .map(|q| q.base64()),
            Some(query_h2800_button_indicator().base64())
        );
        assert_eq!(
            h2800_change_ack_readback_query(
                Base64HexBytes::with_bytes(vec![0x33, 0x41, 0x00]).as_bytes()
            )
            .map(|q| q.base64()),
            Some(query_h2800_power_memory().base64())
        );
        assert_eq!(
            h2800_change_ack_readback_query(
                Base64HexBytes::with_bytes(vec![0x33, 0x4b, 0x00]).as_bytes()
            )
            .map(|q| q.base64()),
            Some(query_h2800_brightness_pref().base64())
        );
        // Non-zero payloads, `aa ...` readbacks, and short frames must return None.
        assert!(h2800_change_ack_readback_query(
            Base64HexBytes::with_bytes(vec![0x33, 0x48, 0x01]).as_bytes()
        )
        .is_none());
        assert!(h2800_change_ack_readback_query(query_h2800_radar_config().as_bytes()).is_none());
        assert!(h2800_change_ack_readback_query(&[0xa3, 0x5e, 0x01]).is_none());
    }
}
