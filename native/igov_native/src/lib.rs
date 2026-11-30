mod csv_ingest;
mod office_scan;
mod pdf_scan;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

#[pyfunction]
#[pyo3(signature = (data, strict_uri = false, max_objects = 20000))]
fn inspect_pdf_bytes(
    py: Python<'_>,
    data: &[u8],
    strict_uri: bool,
    max_objects: usize,
) -> PyResult<(String, usize)> {
    py.allow_threads(|| pdf_scan::scan_pdf(data, strict_uri, max_objects))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn inspect_office_zip(py: Python<'_>, data: &[u8], mode: &str) -> PyResult<String> {
    py.allow_threads(|| office_scan::scan_office(data, mode))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (data, delimiter = b';', start_row = 0, max_rows = 1000))]
fn parse_acquisition_csv_chunk(
    py: Python<'_>,
    data: &[u8],
    delimiter: u8,
    start_row: usize,
    max_rows: usize,
) -> PyResult<(Vec<String>, Vec<(usize, Vec<String>)>, bool)> {
    py.allow_threads(|| csv_ingest::parse_chunk(data, delimiter, start_row, max_rows))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn classification_path_hash(py: Python<'_>, parts: Vec<String>) -> PyResult<String> {
    Ok(py.allow_threads(|| csv_ingest::path_hash(&parts)))
}

#[pymodule]
fn igov_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(inspect_pdf_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_office_zip, m)?)?;
    m.add_function(wrap_pyfunction!(parse_acquisition_csv_chunk, m)?)?;
    m.add_function(wrap_pyfunction!(classification_path_hash, m)?)?;
    Ok(())
}
