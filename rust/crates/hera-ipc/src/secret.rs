//! The type that holds a secret header value (DR-RUST-2 section 6 item 6).

use std::fmt;

use serde::Deserialize;

/// The value of a secret header, such as an API key.
///
/// It arrives once, in a `configure` frame, and leaves only inside a request the gateway sends to
/// that destination. To keep it from leaking anywhere else, this type:
///
/// - prints as `SecretValue(<redacted>)` under `{:?}` and has no `Display`;
/// - is not `Clone`, so there is exactly one copy to reason about;
/// - implements `Deserialize` but not `Serialize`, so it cannot be put into a reply frame.
///
/// The only way to read the value is [`SecretValue::expose`], which is easy to search for.
#[derive(Deserialize)]
#[serde(transparent)]
pub struct SecretValue(String);

impl SecretValue {
    /// Wraps a value. Used by tests and by code that reads a key from somewhere other than a
    /// frame; frames produce `SecretValue`s through `Deserialize`.
    #[must_use]
    pub fn new(value: String) -> Self {
        Self(value)
    }

    /// The secret text, for writing it into an outbound request. Never log or echo the result.
    #[must_use]
    pub fn expose(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for SecretValue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("SecretValue(<redacted>)")
    }
}

#[cfg(test)]
mod tests {
    use super::SecretValue;

    #[test]
    fn debug_output_hides_the_value() {
        let secret = SecretValue::new("sk-test-0123456789".to_owned());
        let printed = format!("{secret:?}");
        assert_eq!(printed, "SecretValue(<redacted>)");
        assert!(!printed.contains("sk-test"));
    }

    #[test]
    fn deserializes_from_a_json_string_and_exposes_it() {
        let secret: SecretValue = serde_json::from_str("\"sk-test\"").unwrap();
        assert_eq!(secret.expose(), "sk-test");
    }

    #[test]
    fn refuses_a_non_string() {
        assert!(serde_json::from_str::<SecretValue>("42").is_err());
    }
}
