use std::collections::HashSet;
use std::io::{Cursor, Read};
use std::sync::OnceLock;

use quick_xml::events::Event;
use quick_xml::Reader;
use regex::Regex;
use sha2::{Digest, Sha256};
use zip::ZipArchive;

const EVIDENCE_MAX_MEMBERS: usize = 2_000;
const EVIDENCE_MAX_UNCOMPRESSED: u64 = 50 * 1024 * 1024;
const EVIDENCE_MAX_RATIO: u64 = 100;

const SCF_MAX_MEMBERS: usize = 250;
const SCF_MAX_UNCOMPRESSED: u64 = 300 * 1024 * 1024;
const SCF_MAX_RATIO: u64 = 120;
const SCF_MAX_ROWS: u64 = 50_000;
const SCF_MAX_COLS: u64 = 1_000;

const STREAM_CHUNK: usize = 64 * 1024;

fn hex_sha256(data: &[u8]) -> String {
    let digest = Sha256::digest(data);
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(out, "{b:02x}");
    }
    out
}

fn dde_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\bdde(?:auto)?\b").expect("valid dde regex"))
}

fn formula_literal_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#""(?:[^"]|"")*"|'(?:[^']|'')*'"#).expect("valid formula literal regex")
    })
}

fn worksheet_ref_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#"(?:^|[\s<])(?:ref|r)=["']([A-Z]{1,6})(\d{1,10})(?::([A-Z]{1,6})(\d{1,10}))?["']"#)
            .expect("valid worksheet ref regex")
    })
}

fn row_index_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"<row\b[^>]*\sr=["'](\d{1,10})["']"#).expect("valid row index regex"))
}

fn col_index(letters: &str) -> u64 {
    let mut idx: u64 = 0;
    for b in letters.bytes() {
        idx = idx * 26 + u64::from(b - b'A' + 1);
    }
    idx
}

fn check_worksheet_bounds(window: &str) -> Result<(), &'static str> {
    for caps in worksheet_ref_regex().captures_iter(window) {
        let c1 = col_index(&caps[1]);
        let r1: u64 = caps[2].parse().unwrap_or(u64::MAX);
        if c1 > SCF_MAX_COLS || r1 > SCF_MAX_ROWS {
            return Err("WORKSHEET_BOUNDS");
        }
        if let (Some(c2_m), Some(r2_m)) = (caps.get(3), caps.get(4)) {
            let c2 = col_index(c2_m.as_str());
            let r2: u64 = r2_m.as_str().parse().unwrap_or(u64::MAX);
            if c2 > SCF_MAX_COLS || r2 > SCF_MAX_ROWS {
                return Err("WORKSHEET_BOUNDS");
            }
        }
    }
    for caps in row_index_regex().captures_iter(window) {
        let r: u64 = caps[1].parse().unwrap_or(u64::MAX);
        if r > SCF_MAX_ROWS {
            return Err("WORKSHEET_BOUNDS");
        }
    }
    Ok(())
}

fn contains_forbidden_xml_tokens(bytes: &[u8]) -> bool {
    let stripped: Vec<u8> = bytes
        .iter()
        .copied()
        .filter(|&b| b != 0)
        .map(|b| b.to_ascii_lowercase())
        .collect();
    stripped.windows(9).any(|w| w == b"<!doctype") || stripped.windows(8).any(|w| w == b"<!entity")
}

fn local_name(raw: &[u8]) -> String {
    let s = String::from_utf8_lossy(raw);
    let tail = s.rsplit(':').next().unwrap_or(&s);
    tail.to_ascii_lowercase()
}

fn is_active_office_name(lower: &str) -> bool {
    const BAD_EXTS: &[&str] = &[".exe", ".dll", ".com", ".bat", ".cmd", ".js", ".vbs", ".bin"];
    if BAD_EXTS.iter().any(|ext| lower.ends_with(ext)) {
        return true;
    }
    lower.contains("vbaproject.bin")
        || lower.contains("/embeddings/")
        || lower.contains("/activex/")
        || lower.contains("/externallinks/")
        || lower.contains("/customui/")
        || lower.contains("/macrosheets/")
        || lower.contains("/dialogsheets/")
        || lower.starts_with("xl/macrosheets/")
        || lower.starts_with("xl/dialogsheets/")
}

fn validate_path(name: &str) -> Result<(), &'static str> {
    if name.is_empty() || name.contains('\\') || name.starts_with('/') {
        return Err("INVALID_PATH");
    }
    for part in name.split('/') {
        if part == ".." || part == "." {
            return Err("INVALID_PATH");
        }
    }
    Ok(())
}

fn inspect_element_attributes(
    e: &quick_xml::events::BytesStart<'_>,
    tag: &str,
    is_rels: bool,
    is_xlsx: bool,
) -> Result<(), &'static str> {
    if is_xlsx && tag == "ddelink" {
        return Err("ACTIVE_OFFICE");
    }
    if is_rels {
        for attr in e.attributes() {
            let attr = attr.map_err(|_| "INVALID_XML")?;
            let key = local_name(attr.key.as_ref());
            let decoded = attr.unescape_value().map_err(|_| "INVALID_XML")?;
            let val = decoded.to_ascii_lowercase();
            if key == "targetmode" && val == "external" {
                return Err("EXTERNAL_REL");
            }
            if key == "type"
                && (val.contains("oleobject")
                    || val.contains("package")
                    || val.contains("attachedtemplate"))
            {
                return Err("ACTIVE_REL");
            }
        }
    }
    if !is_xlsx && tag == "fldsimple" {
        for attr in e.attributes() {
            let attr = attr.map_err(|_| "INVALID_XML")?;
            if local_name(attr.key.as_ref()) == "instr" {
                let decoded = attr.unescape_value().map_err(|_| "INVALID_XML")?;
                if dde_regex().is_match(&decoded) {
                    return Err("ACTIVE_OFFICE");
                }
            }
        }
    }
    Ok(())
}

fn decode_utf16_xml(xml: &[u8]) -> Result<Option<String>, &'static str> {
    let (little_endian, encoded) = match xml {
        [0xFF, 0xFE, rest @ ..] => (true, rest),
        [0xFE, 0xFF, rest @ ..] => (false, rest),
        [b'<', 0, ..] => (true, xml),
        [0, b'<', ..] => (false, xml),
        _ => return Ok(None),
    };
    let units = encoded.chunks_exact(2);
    if !units.remainder().is_empty() {
        return Err("INVALID_XML");
    }
    let units = units.map(|pair| {
        let bytes = [pair[0], pair[1]];
        if little_endian {
            u16::from_le_bytes(bytes)
        } else {
            u16::from_be_bytes(bytes)
        }
    });
    let decoded: Result<String, _> = char::decode_utf16(units).collect();
    decoded.map(Some).map_err(|_| "INVALID_XML")
}

fn scan_evidence_xml(xml: &[u8], lower_name: &str, is_xlsx: bool) -> Result<(), &'static str> {
    let utf8 = decode_utf16_xml(xml)?;
    let xml = utf8.as_deref().map_or(xml, str::as_bytes);
    if contains_forbidden_xml_tokens(xml) {
        return Err("UNSAFE_XML");
    }
    if lower_name == "[content_types].xml" {
        let stripped: Vec<u8> = xml
            .iter()
            .copied()
            .filter(|&b| b != 0)
            .map(|b| b.to_ascii_lowercase())
            .collect();
        if stripped.windows(12).any(|w| w == b"macroenabled") || stripped.windows(3).any(|w| w == b"vba") {
            return Err("MACRO_CONTENT_TYPE");
        }
    }

    let mut reader = Reader::from_reader(xml);
    reader.config_mut().check_end_names = true;
    let mut buf = Vec::new();
    let mut tag_stack: Vec<(String, String)> = Vec::new();
    let mut root_count: usize = 0;
    let mut instr_texts: Vec<String> = Vec::new();
    let is_rels = lower_name.ends_with(".rels");

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(ref e)) => {
                if tag_stack.is_empty() {
                    root_count += 1;
                    if root_count > 1 {
                        return Err("INVALID_XML");
                    }
                }
                let tag = local_name(e.name().as_ref());
                inspect_element_attributes(e, &tag, is_rels, is_xlsx)?;
                tag_stack.push((tag, String::new()));
            }
            Ok(Event::Empty(ref e)) => {
                if tag_stack.is_empty() {
                    root_count += 1;
                    if root_count > 1 {
                        return Err("INVALID_XML");
                    }
                }
                let tag = local_name(e.name().as_ref());
                inspect_element_attributes(e, &tag, is_rels, is_xlsx)?;
            }
            Ok(Event::Text(e)) => {
                let text = e.unescape().map_err(|_| "INVALID_XML")?;
                if let Some((_, current_text)) = tag_stack.last_mut() {
                    current_text.push_str(&text);
                } else if !text.trim().is_empty() {
                    return Err("INVALID_XML");
                }
            }
            Ok(Event::CData(e)) => {
                let text = std::str::from_utf8(e.as_ref()).map_err(|_| "INVALID_XML")?;
                if let Some((_, current_text)) = tag_stack.last_mut() {
                    current_text.push_str(text);
                } else {
                    return Err("INVALID_XML");
                }
            }
            Ok(Event::End(_)) => {
                let Some((tag, text)) = tag_stack.pop() else {
                    return Err("INVALID_XML");
                };
                if is_xlsx
                    && matches!(
                        tag.as_str(),
                        "f" | "definedname" | "formula" | "formula1" | "formula2"
                    )
                {
                    let cleaned = formula_literal_regex().replace_all(&text, "");
                    if cleaned.contains('|') {
                        return Err("ACTIVE_OFFICE");
                    }
                } else if !is_xlsx && tag == "instrtext" && !text.is_empty() {
                    instr_texts.push(text);
                }
            }
            Ok(Event::DocType(_)) => return Err("UNSAFE_XML"),
            Ok(Event::Eof) => break,
            Err(_) => return Err("INVALID_XML"),
            _ => {}
        }
        buf.clear();
    }

    if !tag_stack.is_empty() || root_count != 1 {
        return Err("INVALID_XML");
    }

    if !is_xlsx && !instr_texts.is_empty() {
        let joined_tight = instr_texts.concat();
        let joined_space = instr_texts.join(" ");
        if dde_regex().is_match(&joined_tight) || dde_regex().is_match(&joined_space) {
            return Err("ACTIVE_OFFICE");
        }
    }
    Ok(())
}

pub fn scan_office(data: &[u8], mode: &str) -> Result<String, &'static str> {
    let is_scf = mode == "scf_xlsx";
    let is_xlsx = mode == "evidence_xlsx" || is_scf;
    if !matches!(mode, "evidence_xlsx" | "evidence_docx" | "scf_xlsx") {
        return Err("INVALID_MODE");
    }

    let max_members = if is_scf { SCF_MAX_MEMBERS } else { EVIDENCE_MAX_MEMBERS };
    let max_uncompressed = if is_scf {
        SCF_MAX_UNCOMPRESSED
    } else {
        EVIDENCE_MAX_UNCOMPRESSED
    };
    let max_ratio = if is_scf { SCF_MAX_RATIO } else { EVIDENCE_MAX_RATIO };

    let mut archive = ZipArchive::new(Cursor::new(data)).map_err(|_| "INVALID_ZIP")?;
    let member_count = archive.len();
    if member_count > max_members {
        return Err("TOO_MANY_MEMBERS");
    }

    let mut seen_names: HashSet<String> = HashSet::with_capacity(member_count);
    let mut exact_names: HashSet<String> = HashSet::with_capacity(member_count);
    let mut declared_total: u64 = 0;

    for idx in 0..member_count {
        let entry = archive.by_index_raw(idx).map_err(|_| "INVALID_ZIP")?;
        let name = entry.name().to_string();
        validate_path(&name)?;
        if !is_scf {
            if let Some(unix_mode) = entry.unix_mode() {
                let file_type = unix_mode & 0o170000;
                if file_type != 0 && file_type != 0o100000 && file_type != 0o040000 {
                    return Err("UNSAFE_FILE_TYPE");
                }
            }
            if entry.encrypted() {
                return Err("ENCRYPTED_MEMBER");
            }
        }
        let declared = entry.size();
        let compressed = entry.compressed_size();
        declared_total = declared_total.saturating_add(declared);
        if declared_total > max_uncompressed {
            return Err("UNCOMPRESSED_LIMIT");
        }
        if declared > 1024 * 1024 {
            if is_scf {
                if compressed == 0 || declared > compressed.saturating_mul(max_ratio) {
                    return Err("COMPRESSION_RATIO");
                }
            } else if declared > compressed.max(1).saturating_mul(max_ratio) {
                return Err("COMPRESSION_RATIO");
            }
        }
        let lower = name.to_ascii_lowercase();
        if !is_scf && !seen_names.insert(lower.clone()) {
            return Err("DUPLICATE_PATHS");
        }
        if !is_scf && is_active_office_name(&lower) {
            return Err("ACTIVE_OFFICE");
        }
        exact_names.insert(name);
    }

    if is_scf {
        if !exact_names.contains("[Content_Types].xml") || !exact_names.contains("xl/workbook.xml") {
            return Err("MISSING_REQUIRED");
        }
    } else {
        let required = if is_xlsx {
            "xl/workbook.xml"
        } else {
            "word/document.xml"
        };
        if !seen_names.contains(required) || !seen_names.contains("[content_types].xml") {
            return Err("MISSING_REQUIRED");
        }
    }

    let mut actual_total: u64 = 0;
    let mut chunk = vec![0u8; STREAM_CHUNK];

    for idx in 0..member_count {
        let mut entry = archive.by_index(idx).map_err(|_| "INVALID_ZIP")?;
        if entry.is_dir() {
            continue;
        }
        let declared = entry.size();
        let compressed = entry.compressed_size();
        let lower = entry.name().to_ascii_lowercase();
        let is_xml = lower.ends_with(".xml") || lower.ends_with(".rels");
        let scan_worksheet = is_scf && lower.starts_with("xl/worksheets/") && lower.ends_with(".xml");
        let remaining_budget = max_uncompressed.saturating_sub(actual_total);

        let mut actual_entry: u64 = 0;
        let mut collected: Vec<u8> = Vec::new();
        let mut tail_xml: Vec<u8> = Vec::new();
        let mut tail_ref = String::new();

        loop {
            let max_step = ((remaining_budget - actual_entry) + 1).min(STREAM_CHUNK as u64) as usize;
            let n = entry.read(&mut chunk[..max_step]).map_err(|_| "INVALID_ZIP")?;
            if n == 0 {
                break;
            }
            let slice = &chunk[..n];
            actual_entry += n as u64;
            if actual_entry > remaining_budget {
                return Err("UNCOMPRESSED_LIMIT");
            }
            if is_scf && is_xml {
                let stripped: Vec<u8> = slice.iter().copied().filter(|&b| b != 0).collect();
                let mut window = Vec::with_capacity(tail_xml.len() + stripped.len());
                window.extend_from_slice(&tail_xml);
                window.extend(stripped.iter().map(|b| b.to_ascii_lowercase()));
                if window.windows(9).any(|w| w == b"<!doctype")
                    || window.windows(8).any(|w| w == b"<!entity")
                {
                    return Err("UNSAFE_XML");
                }
                let keep = window.len().min(32);
                tail_xml = window[window.len() - keep..].to_vec();
                if scan_worksheet {
                    let text_chunk = String::from_utf8_lossy(&stripped);
                    let mut ref_win = String::with_capacity(tail_ref.len() + text_chunk.len());
                    ref_win.push_str(&tail_ref);
                    ref_win.push_str(&text_chunk);
                    check_worksheet_bounds(&ref_win)?;
                    let tail_start = ref_win.len().saturating_sub(64);
                    let mut boundary = tail_start;
                    while boundary < ref_win.len() && !ref_win.is_char_boundary(boundary) {
                        boundary += 1;
                    }
                    tail_ref = ref_win[boundary..].to_string();
                }
            } else if !is_scf && is_xml {
                collected.extend_from_slice(slice);
            }
        }

        if actual_entry != declared {
            return Err("INCONSISTENT_SIZE");
        }
        if actual_entry > 1024 * 1024 {
            if is_scf {
                if compressed == 0 || actual_entry > compressed.saturating_mul(max_ratio) {
                    return Err("COMPRESSION_RATIO");
                }
            } else if actual_entry > compressed.max(1).saturating_mul(max_ratio) {
                return Err("COMPRESSION_RATIO");
            }
        }
        actual_total += actual_entry;

        if !is_scf && is_xml {
            scan_evidence_xml(&collected, &lower, is_xlsx)?;
        }
    }

    Ok(hex_sha256(data))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scans_passive_utf16_worksheet_xml_in_both_byte_orders() {
        let xml = "<?xml version=\"1.0\" encoding=\"UTF-16\"?><worksheet><v>Água</v></worksheet>";
        for little_endian in [true, false] {
            let mut bytes = if little_endian { vec![0xFF, 0xFE] } else { vec![0xFE, 0xFF] };
            for unit in xml.encode_utf16() {
                bytes.extend(if little_endian { unit.to_le_bytes() } else { unit.to_be_bytes() });
            }
            assert!(scan_evidence_xml(&bytes, "xl/worksheets/sheet1.xml", true).is_ok());
        }
    }

    #[test]
    fn rejects_non_zip() {
        assert_eq!(scan_office(b"not-a-zip", "scf_xlsx"), Err("INVALID_ZIP"));
    }

    #[test]
    fn detects_worksheet_bounds() {
        assert!(check_worksheet_bounds(r#"<dimension ref="A1:Z50"/>"#).is_ok());
        assert_eq!(
            check_worksheet_bounds(r#"<dimension ref="A1:A99999"/>"#),
            Err("WORKSHEET_BOUNDS")
        );
        assert_eq!(
            check_worksheet_bounds(r#"<row r="1048576"><c><v>1</v></c></row>"#),
            Err("WORKSHEET_BOUNDS")
        );
    }

    #[test]
    fn blocks_cdata_entity_nested_and_malformed_xml_bypasses() {
        assert_eq!(
            scan_evidence_xml(br#"<sheet><f><![CDATA[=cmd|"/C calc"!A0]]></f></sheet>"#, "xl/worksheets/sheet1.xml", true),
            Err("ACTIVE_OFFICE")
        );
        assert_eq!(
            scan_evidence_xml(br#"<w:document><w:instrText><![CDATA[DDEAUTO c:\calc.exe]]></w:instrText></w:document>"#, "word/document.xml", false),
            Err("ACTIVE_OFFICE")
        );
        assert_eq!(
            scan_evidence_xml(br#"<Relationships><Relationship Type="http://schemas/&#x6f;leObject" Target="a"/></Relationships>"#, "word/_rels/document.xml.rels", false),
            Err("ACTIVE_REL")
        );
        assert_eq!(
            scan_evidence_xml(br#"<Relationships><Relationship TargetMode="&#x45;xternal" Target="https://x"/></Relationships>"#, "word/_rels/document.xml.rels", false),
            Err("EXTERNAL_REL")
        );
        assert_eq!(
            scan_evidence_xml(br#"<w:document><w:fldSimple w:instr="&#x44;DEAUTO calc"/></w:document>"#, "word/document.xml", false),
            Err("ACTIVE_OFFICE")
        );
        assert_eq!(
            scan_evidence_xml(br#"<sheet><f>cmd|'/C calc'!A0<x/></f></sheet>"#, "xl/worksheets/sheet1.xml", true),
            Err("ACTIVE_OFFICE")
        );
        assert_eq!(
            scan_evidence_xml(b"not xml at all", "word/document.xml", false),
            Err("INVALID_XML")
        );
        assert_eq!(
            scan_evidence_xml(b"<sheet><f>cmd|'/C calc'!A0", "xl/worksheets/sheet1.xml", true),
            Err("INVALID_XML")
        );
    }
}
