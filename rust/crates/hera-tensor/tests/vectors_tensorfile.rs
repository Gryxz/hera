//! `tests/vectors/dacp/tensorfile.json`: the tensor file codec against the Python reference.

// Helpers outside `#[test]` functions are marked `cfg(test)` so the workspace's test allowances
// (unwrap, expect, panic, indexing) apply to them, as in hera-gpu's tests.
#[cfg(test)]
mod common;

use common::{
    assert_refusal, assert_tensors, cases, hex, is_refusal, list, load, name, outcome, sha256,
    str_of, tensors_in, u16_of, u32_of, u64_of,
};
use hera_tensor::tensorfile::{MAX_BYTES, MAX_TENSORS};
use hera_tensor::{
    Layout, Tensor, Tensors, all_finite, decode, encode, encode_clean, expected_size, layout,
};
use serde_json::Value;

#[cfg(test)]
fn doc() -> Value {
    load("tensorfile.json")
}

/// Rule `many:<n>`: tensors `t00000`, `t00001`, ... of shape `[1]`, each holding its own index.
#[cfg(test)]
fn many(n: usize) -> Tensors {
    (0..n)
        .map(|i| {
            let tensor = Tensor {
                shape: vec![1],
                values: vec![f32::from(u16::try_from(i).unwrap())],
            };
            (format!("t{i:05}"), tensor)
        })
        .collect()
}

#[cfg(test)]
fn tensors_of(case: &Value) -> Tensors {
    match case.get("tensors_rule") {
        Some(rule) => many(str_of(rule).strip_prefix("many:").unwrap().parse().unwrap()),
        None => tensors_in(&case["tensors"]),
    }
}

/// Rules `nest_arrays:<n>` and `nest_objects:<n>`: a body-less file whose header nests `n` deep.
#[cfg(test)]
fn nested_file(rule: &str) -> Vec<u8> {
    let (kind, depth) = rule.split_once(':').unwrap();
    let depth: usize = depth.parse().unwrap();
    let header = match kind {
        "nest_arrays" => format!(
            "{{\"dtype\":{}{},\"salt\":0,\"tensors\":[]}}",
            "[".repeat(depth - 1),
            "]".repeat(depth - 1)
        ),
        "nest_objects" => format!(
            "{}{{\"a\":1{}",
            "{\"a\":".repeat(depth - 1),
            "}".repeat(depth)
        ),
        _ => panic!("unknown rule {rule}"),
    };
    let mut file = b"HDT1".to_vec();
    file.extend_from_slice(&u32::try_from(header.len()).unwrap().to_le_bytes());
    file.extend_from_slice(header.as_bytes());
    file
}

#[cfg(test)]
fn file_of(case: &Value) -> Vec<u8> {
    match case.get("file_rule") {
        Some(rule) => nested_file(str_of(rule)),
        None => hex(str_of(&case["file"])),
    }
}

#[cfg(test)]
fn layout_in(spec: &Value) -> Layout {
    list(spec)
        .iter()
        .map(|entry| {
            let [name, shape] = list(entry) else {
                panic!("bad layout entry {entry}")
            };
            (
                str_of(name).to_owned(),
                list(shape).iter().map(u32_of).collect(),
            )
        })
        .collect()
}

#[cfg(test)]
fn assert_same_bits(got: &Tensors, want: &Tensors, context: &str) {
    assert_eq!(got.len(), want.len(), "{context}");
    for ((got_name, got), (want_name, want)) in got.iter().zip(want) {
        assert_eq!(got_name, want_name, "{context}");
        assert_eq!(got.shape, want.shape, "{context}");
        let bits = |t: &Tensor| t.values.iter().map(|v| v.to_bits()).collect::<Vec<_>>();
        assert_eq!(bits(got), bits(want), "{context}: {got_name}");
    }
}

#[test]
fn constants() {
    let doc = doc();
    assert_eq!(MAX_BYTES as u64, u64_of(&doc["constants"]["MAX_BYTES"]));
    assert_eq!(MAX_TENSORS as u64, u64_of(&doc["constants"]["MAX_TENSORS"]));
}

#[test]
fn encode_vectors() {
    let doc = doc();
    for case in cases(&doc, "encode") {
        let context = name(case);
        let tensors = tensors_of(case);
        let Some(data) = outcome(
            encode(&tensors, u16_of(&case["salt"])),
            &case["expect"],
            &context,
        ) else {
            continue;
        };
        let expect = &case["expect"];
        if let Some(file) = expect.get("file") {
            assert_eq!(data, hex(str_of(file)), "{context}");
        } else {
            assert_eq!(data.len() as u64, u64_of(&expect["file_len"]), "{context}");
            assert_eq!(sha256(&data), str_of(&expect["file_sha256"]), "{context}");
        }
        let (back, salt) = decode(&data).unwrap();
        assert_eq!(salt, u16_of(&case["salt"]), "{context}");
        assert_same_bits(&back, &tensors, &context);
    }
}

#[test]
fn decode_vectors() {
    let doc = doc();
    for case in cases(&doc, "decode") {
        let context = name(case);
        let data = file_of(case);
        let expect = &case["expect"];
        let got = decode(&data);
        // `layout` makes every check `decode` makes, so it accepts and refuses the same files.
        match (&got, layout(&data)) {
            (Ok((tensors, _)), Ok(lay)) => {
                let shapes: Layout = tensors
                    .iter()
                    .map(|(n, t)| (n.clone(), t.shape.clone()))
                    .collect();
                assert_eq!(lay, shapes, "{context}: layout");
            }
            (Err(a), Err(b)) => assert_eq!(*a, b, "{context}: layout"),
            (a, b) => panic!("{context}: decode {a:?} but layout {b:?}"),
        }
        if let Some((tensors, salt)) = outcome(got, expect, &context) {
            assert_eq!(salt, u16_of(&expect["salt"]), "{context}");
            assert_tensors(&tensors, &expect["tensors"], &context);
        }
    }
}

#[test]
fn layout_vectors() {
    let doc = doc();
    for case in cases(&doc, "layout") {
        let context = name(case);
        let got = layout(&hex(str_of(&case["file"])));
        if let Some(lay) = outcome(got, &case["expect"], &context) {
            assert_eq!(lay, layout_in(&case["expect"]["layout"]), "{context}");
        }
    }
}

#[test]
fn expected_size_vectors() {
    let doc = doc();
    for case in cases(&doc, "expected_size") {
        let context = name(case);
        let lay = layout_in(&case["layout"]);
        let got = expected_size(&lay, u16_of(&case["salt"]));
        if let Some(size) = outcome(got, &case["expect"], &context) {
            let want: u128 = str_of(&case["expect"]["size"]).parse().unwrap();
            assert_eq!(size, want, "{context}");
        }
    }
}

#[test]
fn encode_clean_vectors() {
    let doc = doc();
    for case in cases(&doc, "encode_clean") {
        let context = name(case);
        let tensors = tensors_in(&case["tensors"]);
        let blocked = &case["blocked"];
        let mut asked: Vec<String> = Vec::new();
        let got = encode_clean(&tensors, |digest| {
            let digest = String::from_utf8(digest.to_vec()).unwrap();
            let hit = blocked == "all" || list(blocked).iter().any(|b| b == digest.as_str());
            asked.push(digest);
            hit
        });
        let expect = &case["expect"];
        if is_refusal(expect) {
            assert_refusal(got.unwrap_err(), expect, &context);
            assert_eq!(asked.len(), 4096, "{context}: every salt asked");
            continue;
        }
        let (data, salt) = got.unwrap();
        assert_eq!(salt, u16_of(&expect["salt"]), "{context}");
        assert_eq!(sha256(&data), str_of(&expect["file_sha256"]), "{context}");
        let want: Vec<&str> = list(&expect["asked"]).iter().map(str_of).collect();
        assert_eq!(asked, want, "{context}");
    }
}

#[test]
fn all_finite_vectors() {
    let doc = doc();
    for case in cases(&doc, "all_finite") {
        let want = case["expect"]["all_finite"].as_bool().unwrap();
        assert_eq!(
            all_finite(&tensors_in(&case["tensors"])),
            want,
            "{}",
            name(case)
        );
    }
}
