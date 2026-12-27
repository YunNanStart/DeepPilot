//! FastLane protocol structs and canonical 8-key cmd_sha256 (byte-identical to Python).
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::sha::{sha256, sha256_hex};

pub const FASTLANE_PATH: &str = "/fastlane/v1/session";
pub const HEADER_SIZE: usize = 21;
pub const KIND_SCREEN: u8 = 1;
pub const KIND_AUDIO_IN: u8 = 2;
pub const OWNER_APP_DOMAIN: &str = "fastlane owner app\n";
pub const OWNER_BRAIN_DOMAIN: &str = "fastlane owner brain\n";

static ID_COUNTER: AtomicU64 = AtomicU64::new(1);

pub fn unique_id(prefix: &str) -> String {
    let n = ID_COUNTER.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    let pid = std::process::id() as u64;
    format!("{}{:016x}{:016x}", prefix, nanos ^ (pid << 32), n)
}

pub fn make_envelope(type_: &str, data: Value, session: Option<&str>) -> Value {
    json!({
        "v": 1,
        "type": type_,
        "id": unique_id("e_"),
        "session": session,
        "ts": unix_secs(),
        "data": data,
    })
}

pub fn unix_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn constant_time_eq_str(a: &str, b: &str) -> bool {
    crate::sha::constant_time_eq(a.as_bytes(), b.as_bytes())
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RawEnvelope {
    pub v: u8,
    #[serde(rename = "type")]
    pub type_: String,
    pub id: String,
    pub session: Option<String>,
    pub ts: f64,
    pub data: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TargetPoint {
    pub x: f64,
    pub y: f64,
    pub display: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ElementRef {
    pub table: String,
    pub n: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WireFastCommand {
    pub cmd_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub overwrite: Option<bool>,
    pub op_id: String,
    pub task_id: u64,
    pub epoch: u64,
    pub revision: u64,
    pub lease_id: String,
    pub confirm_id: String,
    pub channel: String,
    pub line: String,
    pub mode: String,
    pub view_key: u64,
    pub frame_seq: u64,
    pub captured_after_t: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub target: Option<TargetPoint>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub element: Option<ElementRef>,
    pub pid: Option<u32>,
    pub pid_start: Option<u64>,
    pub ax_only: bool,
    pub confirmed: bool,
    pub payload_sha256: String,
    pub timeout_ms: u32,
    pub settle_hint: String,
}

impl WireFastCommand {
    #[allow(clippy::too_many_arguments)]
    pub fn result(
        &self,
        outcome: &str,
        error: Option<String>,
        typed_chars: u64,
        release_confirmed: bool,
        at: f64,
        via: Option<&str>,
    ) -> FastCommandResult {
        let ok = outcome == "executed" || outcome == "already_satisfied";
        FastCommandResult {
            cmd_id: self.cmd_id.clone(),
            op_id: self.op_id.clone(),
            task_id: self.task_id,
            ok,
            at,
            outcome: outcome.to_string(),
            typed_chars,
            release_confirmed,
            verified: "unknown".to_string(),
            error: if ok {
                None
            } else {
                error.or_else(|| Some("not_dispatched: refused".to_string()))
            },
            observed: via.map(|v| json!({"via": v})),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FastCommandResult {
    pub cmd_id: String,
    pub op_id: String,
    pub task_id: u64,
    pub ok: bool,
    pub at: f64,
    pub outcome: String,
    pub typed_chars: u64,
    pub release_confirmed: bool,
    pub verified: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub observed: Option<Value>,
}

pub fn pack_media_header(kind: u8, ts: f64, seq: u32, view_key: u64) -> Vec<u8> {
    let mut out = Vec::with_capacity(HEADER_SIZE);
    out.push(kind);
    out.extend_from_slice(&ts.to_bits().to_be_bytes());
    out.extend_from_slice(&seq.to_be_bytes());
    out.extend_from_slice(&view_key.to_be_bytes());
    out
}

pub fn unpack_media_header(bytes: &[u8]) -> Result<(u8, f64, u32, u64, &[u8]), String> {
    if bytes.len() < HEADER_SIZE {
        return Err("binary frame shorter than 21 bytes".into());
    }
    let kind = bytes[0];
    let ts = f64::from_bits(u64::from_be_bytes(bytes[1..9].try_into().unwrap()));
    let seq = u32::from_be_bytes(bytes[9..13].try_into().unwrap());
    let vk = u64::from_be_bytes(bytes[13..21].try_into().unwrap());
    if !ts.is_finite() || ts < 0.0 || seq < 1 {
        return Err("invalid ts or seq in binary frame".into());
    }
    Ok((kind, ts, seq, vk, &bytes[HEADER_SIZE..]))
}

/// Escape a string exactly like Python `json.dumps(..., ensure_ascii=False)`.
pub fn python_json_escape_into(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{0008}' => out.push_str("\\b"),
            '\u{000C}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

#[allow(clippy::too_many_arguments)]
pub fn canonical_hash_json(
    channel: &str,
    line_sha: &str,
    epoch: u64,
    n: u64,
    revision: u64,
    table: &str,
    task_id: u64,
    view_key: u64,
) -> Vec<u8> {
    let mut s = String::with_capacity(256);
    s.push('{');
    s.push_str("\"channel\":");
    python_json_escape_into(channel, &mut s);
    s.push_str(",\"cmd_line_sha256\":");
    python_json_escape_into(line_sha, &mut s);
    s.push_str(&format!(
        ",\"epoch\":{},\"n\":{},\"revision\":{},\"table\":",
        epoch, n, revision
    ));
    python_json_escape_into(table, &mut s);
    s.push_str(&format!(",\"task_id\":{},\"view_key\":{}", task_id, view_key));
    s.push('}');
    s.into_bytes()
}

#[allow(clippy::too_many_arguments)]
pub fn cmd_sha256(
    channel: &str,
    line: &str,
    task_id: u64,
    epoch: u64,
    revision: u64,
    view_key: u64,
    element_table: &str,
    element_n: u64,
) -> String {
    let line_sha = sha256_hex(line.as_bytes());
    let bytes = canonical_hash_json(
        channel, &line_sha, epoch, element_n, revision, element_table, task_id, view_key,
    );
    crate::sha::hex_lower(&sha256(&bytes))
}

pub fn owner_proof_hex(token: &str, domain: &str, nonce: &str) -> String {
    crate::sha::hex_lower(&crate::sha::hmac_sha256(
        token.as_bytes(),
        format!("{}{}", domain, nonce).as_bytes(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn repo_file(rel: &str) -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..").join(rel)
    }

    #[test]
    fn all_42_python_hash_golden_vectors_match() {
        let p = repo_file("protocol/fastlane-hash-vectors.json");
        let txt = std::fs::read_to_string(&p).expect("read hash vectors");
        let vectors: Value = serde_json::from_str(&txt).unwrap();
        let arr = vectors.as_array().unwrap();
        assert!(arr.len() >= 40);
        for v in arr {
            let f = &v["fields"];
            let got = {
                let channel = f["channel"].as_str().unwrap();
                let line_sha = f["cmd_line_sha256"].as_str().unwrap();
                let bytes = canonical_hash_json(
                    channel,
                    line_sha,
                    f["epoch"].as_u64().unwrap(),
                    f["n"].as_u64().unwrap(),
                    f["revision"].as_u64().unwrap(),
                    f["table"].as_str().unwrap(),
                    f["task_id"].as_u64().unwrap(),
                    f["view_key"].as_u64().unwrap(),
                );
                crate::sha::hex_lower(&sha256(&bytes))
            };
            assert_eq!(got, v["cmd_sha256"].as_str().unwrap(), "vector {} mismatch", v["index"]);
            let inp = &v["input"];
            let got2 = cmd_sha256(
                inp["channel"].as_str().unwrap(),
                inp["line"].as_str().unwrap(),
                inp["task_id"].as_u64().unwrap(),
                inp["epoch"].as_u64().unwrap(),
                inp["revision"].as_u64().unwrap(),
                inp["view_key"].as_u64().unwrap(),
                inp["element_table"].as_str().unwrap(),
                inp["element_n"].as_u64().unwrap(),
            );
            assert_eq!(got2, v["cmd_sha256"].as_str().unwrap());
        }
    }

    #[test]
    fn wire_command_strict_unknown_fields_rejected_and_roundtrip() {
        let doc: Value = serde_json::from_str(
            &std::fs::read_to_string(repo_file("protocol/fastlane-protocol.v1.json")).unwrap(),
        )
        .unwrap();
        for ex in doc["examples"].as_array().unwrap() {
            let env: RawEnvelope = serde_json::from_value(ex.clone()).expect("RawEnvelope strict parse");
            let back = serde_json::to_value(&env).unwrap();
            assert_eq!(&back, ex, "envelope roundtrip mismatch for {}", ex["type"]);
            if ex["type"] == "computer.commands" {
                let cmd: WireFastCommand =
                    serde_json::from_value(ex["data"]["cmds"][0].clone()).unwrap();
                let bad = serde_json::to_value(&cmd).unwrap();
                assert_eq!(bad, ex["data"]["cmds"][0]);
                let mut bad2 = bad;
                bad2["unexpected"] = json!(1);
                assert!(serde_json::from_value::<WireFastCommand>(bad2).is_err());
            }
        }
    }

    #[test]
    fn binary_header_roundtrip() {
        let mut raw = pack_media_header(1, 123.5, 9, 3);
        raw.extend_from_slice(b"payload");
        let (k, ts, seq, vk, body) = unpack_media_header(&raw).unwrap();
        assert_eq!((k, ts, seq, vk, body), (1, 123.5, 9, 3, &b"payload"[..]));
        assert!(unpack_media_header(&raw[..10]).is_err());
    }
}
