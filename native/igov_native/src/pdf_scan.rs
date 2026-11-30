use std::collections::HashSet;

use lopdf::{Dictionary, Document, Object, ObjectId};
use sha2::{Digest, Sha256};

const MAX_CONTAINER_NESTING: usize = 128;

const BASE_ACTIVE_KEYS: &[&[u8]] = &[
    b"AA",
    b"AcroForm",
    b"EF",
    b"EmbeddedFiles",
    b"JS",
    b"JavaScript",
    b"Launch",
    b"OpenAction",
    b"RichMediaContent",
    b"RichMediaSettings",
    b"XFA",
];

const STRICT_EXTRA_KEYS: &[&[u8]] = &[
    b"EmbeddedFile",
    b"GoToR",
    b"ImportData",
    b"RichMedia",
    b"SubmitForm",
    b"URI",
];

const BASE_ACTIVE_ACTIONS: &[&[u8]] = &[
    b"GoToE",
    b"GoToR",
    b"ImportData",
    b"JavaScript",
    b"Launch",
    b"Movie",
    b"Rendition",
    b"Sound",
    b"SubmitForm",
];

const ACTIVE_SUBTYPES: &[&[u8]] = &[
    b"FileAttachment",
    b"Movie",
    b"RichMedia",
    b"Screen",
    b"Sound",
    b"Widget",
];

const ACTIVE_TYPES: &[&[u8]] = &[b"Filespec"];

fn hex_sha256(data: &[u8]) -> String {
    let digest = Sha256::digest(data);
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(out, "{b:02x}");
    }
    out
}

fn is_forbidden_key(key: &[u8], strict_uri: bool) -> bool {
    BASE_ACTIVE_KEYS.contains(&key) || (strict_uri && STRICT_EXTRA_KEYS.contains(&key))
}

fn is_forbidden_action(name: &[u8], strict_uri: bool) -> bool {
    BASE_ACTIVE_ACTIONS.contains(&name) || (strict_uri && name == b"URI")
}

/// Guard against deeply nested PDF array/dictionary bombs before invoking the parser.
fn check_pdf_nesting_depth(data: &[u8]) -> Result<(), &'static str> {
    let mut i = 0;
    let len = data.len();
    let mut depth: usize = 0;
    let mut paren_depth: usize = 0;
    let mut in_comment = false;
    while i < len {
        let b = data[i];
        if in_comment {
            if b == b'\n' || b == b'\r' {
                in_comment = false;
            }
            i += 1;
            continue;
        }
        if paren_depth > 0 {
            if b == b'\\' {
                i += 2;
                continue;
            }
            if b == b'(' {
                paren_depth += 1;
            } else if b == b')' {
                paren_depth -= 1;
            }
            i += 1;
            continue;
        }
        // Skip binary stream bodies so arbitrary compressed bytes never trigger false depth alerts.
        if b == b's' && data[i..].starts_with(b"stream") {
            let after = i + 6;
            if after < len && (data[after] == b'\n' || (data[after] == b'\r' && after + 1 < len && data[after + 1] == b'\n')) {
                if let Some(rel) = data[after..].windows(9).position(|w| w == b"endstream") {
                    i = after + rel + 9;
                    continue;
                }
            }
        }
        match b {
            b'%' => {
                in_comment = true;
                i += 1;
            }
            b'(' => {
                paren_depth = 1;
                i += 1;
            }
            b'[' => {
                depth += 1;
                if depth > MAX_CONTAINER_NESTING {
                    return Err("TOO_COMPLEX");
                }
                i += 1;
            }
            b']' => {
                depth = depth.saturating_sub(1);
                i += 1;
            }
            b'<' if i + 1 < len && data[i + 1] == b'<' => {
                depth += 1;
                if depth > MAX_CONTAINER_NESTING {
                    return Err("TOO_COMPLEX");
                }
                i += 2;
            }
            b'>' if i + 1 < len && data[i + 1] == b'>' => {
                depth = depth.saturating_sub(1);
                i += 2;
            }
            _ => {
                i += 1;
            }
        }
    }
    Ok(())
}

fn resolve_name<'a>(doc: &'a Document, obj: &'a Object) -> Option<&'a [u8]> {
    let mut current = obj;
    let mut seen: HashSet<ObjectId> = HashSet::new();
    while let Object::Reference(id) = current {
        if !seen.insert(*id) {
            return None;
        }
        match doc.objects.get(id) {
            Some(next) => current = next,
            None => return None,
        }
    }
    match current {
        Object::Name(name) => Some(name.as_slice()),
        _ => None,
    }
}

fn inspect_dict<'a>(
    doc: &'a Document,
    dict: &'a Dictionary,
    strict_uri: bool,
    stack: &mut Vec<&'a Object>,
) -> Result<(), &'static str> {
    for (key, child) in dict.iter() {
        if is_forbidden_key(key.as_slice(), strict_uri) {
            return Err("ACTIVE_CONTENT");
        }
        stack.push(child);
    }
    if let Ok(action) = dict.get(b"S") {
        if let Some(name) = resolve_name(doc, action) {
            if is_forbidden_action(name, strict_uri) {
                return Err("ACTIVE_CONTENT");
            }
        }
    }
    if let Ok(subtype) = dict.get(b"Subtype") {
        if let Some(name) = resolve_name(doc, subtype) {
            if ACTIVE_SUBTYPES.contains(&name) {
                return Err("ACTIVE_CONTENT");
            }
        }
    }
    if let Ok(obj_type) = dict.get(b"Type") {
        if let Some(name) = resolve_name(doc, obj_type) {
            if ACTIVE_TYPES.contains(&name) {
                return Err("ACTIVE_CONTENT");
            }
        }
    }
    Ok(())
}

pub fn scan_pdf(data: &[u8], strict_uri: bool, max_objects: usize) -> Result<(String, usize), &'static str> {
    if !data.starts_with(b"%PDF-") {
        return Err("INVALID_SIGNATURE");
    }
    check_pdf_nesting_depth(data)?;
    let doc = Document::load_mem(data).map_err(|_| "INVALID_PDF")?;
    if doc.is_encrypted() {
        return Err("ENCRYPTED");
    }

    // Walk bounded object graph BEFORE doc.get_pages() so cyclic/exponential /Pages DAGs cannot DoS.
    let mut seen_indirect: HashSet<ObjectId> = HashSet::new();
    let mut stack: Vec<&Object> = Vec::new();
    let mut inspected: usize = 1;
    if inspected > max_objects {
        return Err("TOO_COMPLEX");
    }
    inspect_dict(&doc, &doc.trailer, strict_uri, &mut stack)?;

    while let Some(value) = stack.pop() {
        inspected += 1;
        if inspected > max_objects {
            return Err("TOO_COMPLEX");
        }
        match value {
            Object::Reference(id) => {
                if seen_indirect.insert(*id) {
                    if let Some(target) = doc.objects.get(id) {
                        stack.push(target);
                    }
                }
            }
            Object::Dictionary(dict) => {
                inspect_dict(&doc, dict, strict_uri, &mut stack)?;
            }
            Object::Stream(stream) => {
                // Borrow stream.dict directly without cloning multi-MiB stream.content buffers.
                inspect_dict(&doc, &stream.dict, strict_uri, &mut stack)?;
            }
            Object::Array(arr) => {
                for item in arr {
                    stack.push(item);
                }
            }
            _ => {}
        }
    }

    let pages = doc.get_pages();
    if pages.is_empty() && !strict_uri {
        return Err("EMPTY_PAGES");
    }

    Ok((hex_sha256(data), pages.len()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_non_pdf_signature() {
        assert_eq!(scan_pdf(b"not a pdf", false, 20_000), Err("INVALID_SIGNATURE"));
    }

    #[test]
    fn rejects_corrupted_pdf() {
        assert_eq!(scan_pdf(b"%PDF-1.7\ngarbage", false, 20_000), Err("INVALID_PDF"));
    }

    #[test]
    fn rejects_deeply_nested_pdf_containers() {
        let mut bomb = b"%PDF-1.7\n1 0 obj\n".to_vec();
        bomb.extend(std::iter::repeat_n(b'[', 500));
        bomb.extend(std::iter::repeat_n(b']', 500));
        bomb.extend_from_slice(b"\nendobj\n");
        assert_eq!(scan_pdf(&bomb, false, 20_000), Err("TOO_COMPLEX"));
    }
}
