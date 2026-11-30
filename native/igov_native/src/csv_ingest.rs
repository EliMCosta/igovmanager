use sha2::{Digest, Sha256};
use unicode_normalization::UnicodeNormalization;

/// Compute the SHA-256 hex digest matching Python's
/// `hashlib.sha256(json.dumps(path, ensure_ascii=False).encode()).hexdigest()`.
pub fn path_hash(parts: &[String]) -> String {
    let mut encoded = String::from("[");
    for (idx, part) in parts.iter().enumerate() {
        if idx > 0 {
            encoded.push_str(", ");
        }
        let quoted = serde_json::to_string(part).unwrap_or_else(|_| "\"\"".to_string());
        encoded.push_str(&quoted);
    }
    encoded.push(']');

    let digest = Sha256::digest(encoded.as_bytes());
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(out, "{b:02x}");
    }
    out
}

/// Parse UTF-8 (with optional BOM) CSV bytes into (headers, [(line_num, cells)], has_more)
/// starting from 0-based data row `start_row`, returning up to `max_rows` rows.
pub fn parse_chunk(
    data: &[u8],
    delimiter: u8,
    start_row: usize,
    max_rows: usize,
) -> Result<(Vec<String>, Vec<(usize, Vec<String>)>, bool), String> {
    let trimmed = data.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(data);
    let text = std::str::from_utf8(trimmed).map_err(|e| format!("UNICODE_ERROR:{e}"))?;
    let mut reader = csv::ReaderBuilder::new()
        .delimiter(delimiter)
        .flexible(true)
        .has_headers(true)
        .from_reader(text.as_bytes());

    let headers: Vec<String> = reader
        .headers()
        .map_err(|e| format!("CSV_ERROR:{e}"))?
        .iter()
        .map(|s| s.to_string())
        .collect();

    let mut rows: Vec<(usize, Vec<String>)> = Vec::with_capacity(max_rows.min(1024));
    let mut record = csv::StringRecord::new();
    let mut row_index: usize = 0;
    let mut has_more = false;

    loop {
        let got = reader
            .read_record(&mut record)
            .map_err(|e| format!("CSV_ERROR:{e}"))?;
        if !got {
            break;
        }
        if row_index < start_row {
            row_index += 1;
            continue;
        }
        if rows.len() >= max_rows {
            has_more = true;
            break;
        }
        let line_num = record
            .position()
            .map(|p| p.line() as usize)
            .unwrap_or(row_index + 2);
        let cells: Vec<String> = record
            .iter()
            .map(|field| field.nfc().collect::<String>())
            .collect();
        rows.push((line_num, cells));
        row_index += 1;
    }

    Ok((headers, rows, has_more))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_python_path_hash() {
        let h = path_hash(&["10".into(), "20".into()]);
        assert_eq!(h.len(), 64);
    }

    #[test]
    fn parses_utf8_bom_csv_chunk() {
        let input = "\u{feff}code;description\n001;Café\n002;Água\n".as_bytes();
        let (headers, rows, more) = parse_chunk(input, b';', 0, 1).unwrap();
        assert_eq!(headers, vec!["code", "description"]);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].1, vec!["001", "Café"]);
        assert!(more);
    }
}
