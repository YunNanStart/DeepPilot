//! Virtual-key <-> Freefall key-name helpers for `client.state` held reporting.

pub fn vk_to_name(vk: u16) -> String {
    match vk {
        0x10 | 0xA0 => "shift".into(),
        0xA1 => "shift".into(),
        0x11 | 0xA2 => "ctrl".into(),
        0xA3 => "ctrl".into(),
        0x12 | 0xA4 => "alt".into(),
        0xA5 => "alt".into(),
        0x5B | 0x5C => "win".into(),
        0x0D => "return".into(),
        0x09 => "tab".into(),
        0x1B => "esc".into(),
        0x20 => "space".into(),
        0x08 => "backspace".into(),
        0x2E => "delete".into(),
        0x2D => "insert".into(),
        0x24 => "home".into(),
        0x23 => "end".into(),
        0x21 => "pageup".into(),
        0x22 => "pagedown".into(),
        0x25 => "left".into(),
        0x26 => "up".into(),
        0x27 => "right".into(),
        0x28 => "down".into(),
        0x30..=0x39 => ((b'0' + (vk - 0x30) as u8) as char).to_string(),
        0x41..=0x5A => ((b'a' + (vk - 0x41) as u8) as char).to_string(),
        0x70..=0x7B => format!("f{}", vk - 0x70 + 1),
        _ => format!("vk_{}", vk),
    }
}
