"""Tests that verify the parser can handle all real invoice samples.

This test is intentionally opt-in and requires real invoice samples to exist.
It serves as a regression test for:
- v4.3 Invoices (which missed initial fixtures)
- Lines without CodigoComercial (fixed in d9e2b0c)
- Notas de Crédito (which should be skipped)
"""

import pathlib

import pytest

from cartiq.parser import NotAnInvoice, parse_invoice


@pytest.fixture
def sample_xml_files():
    """Get all XML files from samples/ directory."""
    samples_dir = pathlib.Path(__file__).parent.parent.parent / "samples"
    if not samples_dir.exists():
        pytest.skip("samples/ directory not found")
    return list(samples_dir.rglob("*.xml"))


def test_parse_all_sample_invoices(sample_xml_files):
    """Parse all XML files under samples/ and fail on any exception.

    This test catches regressions in the parser that synthetic fixtures might miss.
    """
    failed_files = []
    skipped_files = []

    for xml_path in sample_xml_files:
        try:
            with open(xml_path, "rb") as f:
                xml_bytes = f.read()
            result = parse_invoice(xml_bytes)

            # Check if it's a valid Invoice or NotAnInvoice
            if isinstance(result, NotAnInvoice):
                # Notas de Crédito and Mensajes de Hacienda should be skipped
                skipped_files.append(xml_path.name)
            # Valid Invoice parsed successfully - nothing to do

        except ValueError as e:
            failed_files.append((xml_path.name, str(e)))
        except Exception as e:
            failed_files.append((xml_path.name, f"{type(e).__name__}: {e}"))

    # If we got here, all files were processed
    # Report failures and skips
    if failed_files:
        pytest.fail(
            f"Failed to parse {len(failed_files)} file(s):\n"
            + "\n".join(f"  {f}: {e}" for f, e in sorted(failed_files))
        )

    if skipped_files:
        pytest.skip(
            f"Skipped {len(skipped_files)} file(s) as NotAnInvoice"
        )

    # If we get here, all files parsed successfully
    pytest.skip("All files parsed successfully (no assertions needed)")
