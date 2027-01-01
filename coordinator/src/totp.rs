//! RFC 6238 authenticator codes (SHA-1, six digits, 30 seconds) and one-time recovery codes.

use base64::Engine;
use rand::rngs::SysRng;
use rand::TryRng;
use ring::hmac;

const ALPHABET: &[u8; 32] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
/// Recovery codes generated when TOTP is turned on.
pub const RECOVERY_CODES: usize = 10;

fn random<const N: usize>() -> [u8; N] {
    let mut bytes = [0u8; N];
    SysRng.try_fill_bytes(&mut bytes).expect("operating system random source");
    bytes
}

/// A new 160-bit secret, Base32 without padding.
pub fn new_secret() -> String {
    let mut out = String::new();
    let (mut buffer, mut bits) = (0u16, 0u8);
    for byte in random::<20>() {
        buffer = (buffer << 8) | u16::from(byte);
        bits += 8;
        while bits >= 5 {
            bits -= 5;
            out.push(ALPHABET[usize::from((buffer >> bits) & 31)] as char);
        }
    }
    out
}

fn decode(secret: &str) -> Option<Vec<u8>> {
    if secret.is_empty() || secret.len() > 128 {
        return None;
    }
    let mut out = Vec::new();
    let (mut buffer, mut bits) = (0u16, 0u8);
    for byte in secret.bytes() {
        let digit = ALPHABET.iter().position(|c| *c == byte.to_ascii_uppercase())?;
        buffer = (buffer << 5) | u16::try_from(digit).ok()?;
        bits += 5;
        if bits >= 8 {
            bits -= 8;
            out.push((buffer >> bits) as u8);
        }
    }
    Some(out)
}

/// The code of `secret` at a Unix time.
pub fn code(secret: &str, unix_time: i64) -> Option<String> {
    let key = hmac::Key::new(hmac::HMAC_SHA1_FOR_LEGACY_USE_ONLY, &decode(secret)?);
    let counter = u64::try_from(unix_time).ok()? / 30;
    let mac = hmac::sign(&key, &counter.to_be_bytes());
    let bytes = mac.as_ref();
    let offset = usize::from(bytes[bytes.len() - 1] & 0x0f);
    let value = u32::from_be_bytes(bytes[offset..offset + 4].try_into().ok()?) & 0x7fff_ffff;
    Some(format!("{:06}", value % 1_000_000))
}

/// The 30-second step whose code is `candidate`: the current one or one on either side (clock skew).
/// The caller consumes the step, so that a code works once.
pub fn matching_step(secret: &str, candidate: &str, unix_time: i64) -> Option<i64> {
    if candidate.len() != 6 || !candidate.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    [0, -30, 30].into_iter().find_map(|delta| {
        let at = unix_time + delta;
        code(secret, at).is_some_and(|c| crate::auth::ct_eq(&c, candidate)).then_some(at / 30)
    })
}

/// 80 random bits as `XXXX-XXXX-XXXX-XXXX-XXXX`. That many cannot be guessed from a stolen hash, so
/// they are stored as SHA-256 and checking one costs no password hashing.
pub fn new_recovery_code() -> String {
    let value = hex::encode_upper(random::<10>());
    format!("{}-{}-{}-{}-{}", &value[0..4], &value[4..8], &value[8..12], &value[12..16], &value[16..20])
}

/// The form that is hashed and compared: letters and digits only, upper case.
pub fn normalize_recovery_code(code: &str) -> String {
    code.chars().filter(char::is_ascii_alphanumeric).map(|c| c.to_ascii_uppercase()).collect()
}

/// The `otpauth` address an authenticator app imports.
pub fn otpauth_uri(username: &str, secret: &str) -> String {
    // Usernames are limited to letters, digits and `._-@`.
    let label = username.replace('@', "%40");
    format!("otpauth://totp/LLM%20Bridge:{label}?secret={secret}&issuer=LLM%20Bridge&algorithm=SHA1&digits=6&period=30")
}

/// Short public identifier of a browser session, unrelated to its cookie.
pub fn new_public_id() -> String {
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(random::<16>())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn totp_matches_the_rfc_6238_sha1_vector_and_accepts_only_adjacent_steps() {
        let secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ";
        assert_eq!(code(secret, 59).as_deref(), Some("287082"));
        assert_eq!(matching_step(secret, "287082", 59), Some(1));
        assert_eq!(matching_step(secret, "287082", 89), Some(1));
        assert_eq!(matching_step(secret, "287082", 120), None);
        assert_eq!(matching_step(secret, "28708", 59), None);
        assert_eq!(new_secret().len(), 32);
        assert_eq!(normalize_recovery_code(" b72f-9c15 "), "B72F9C15");
    }
}
