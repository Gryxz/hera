//! Property tests: no input string makes a classifier panic, parsing round-trips through the
//! canonical text, and the two classifiers never both accept an address.

use std::net::IpAddr;

use hera_netcheck::{
    ipv4_form, is_global_address, is_local_address, is_loopback_host, is_loopback_url,
    parse_address, tool_url_problem, worker_url_problem,
};
use proptest::prelude::*;

/// Strings made of the characters addresses and URLs are built from, so that most cases get
/// past the first check.
fn address_like() -> impl Strategy<Value = String> {
    "[0-9a-fA-F:.%/\\[\\]x ]{0,48}"
}

fn url_like() -> impl Strategy<Value = String> {
    concat!(
        "(https?|HTTPS|ftp|)(://|:/|:)?",
        "([a-z0-9.\\-]{0,20}|\\[[0-9a-f:.%v]{0,24}\\])",
        "(:[0-9]{0,6})?(/[a-z/]{0,8})?[?#@]?",
    )
}

proptest! {
    #[test]
    fn classifiers_never_panic(text in any::<String>()) {
        let _ = is_global_address(&text);
        let _ = is_local_address(&text);
        let _ = parse_address(&text);
        let _ = is_loopback_host(&text);
        let _ = is_loopback_url(&text);
        let _ = tool_url_problem(&text);
        let _ = worker_url_problem(&text);
    }

    #[test]
    fn url_rules_never_panic_on_url_like_text(url in url_like()) {
        let _ = is_loopback_url(&url);
        let _ = tool_url_problem(&url);
        let _ = worker_url_problem(&url);
    }

    #[test]
    fn a_global_address_is_never_local(text in address_like()) {
        prop_assert!(!(is_global_address(&text) && is_local_address(&text)));
    }

    #[test]
    fn parsed_addresses_round_trip(text in address_like()) {
        if let Ok(ip) = parse_address(&text) {
            prop_assert_eq!(parse_address(&ip.to_string()), Ok(ip));
        }
    }

    #[test]
    fn any_ip_round_trips_and_keeps_its_ipv4_form(ip in any::<IpAddr>()) {
        prop_assert_eq!(parse_address(&ip.to_string()), Ok(ip));
        let form = ipv4_form(ip);
        prop_assert!(form == ip || form.is_ipv4());
    }
}
