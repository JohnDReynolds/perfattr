"""Tests for canonical source-frame normalization, CSV loading and classification metadata."""

from __future__ import annotations

import io
import os
from pathlib import Path
from threading import Lock
from typing import Any, cast

import numpy as np
import pandas as pd
import pytest

from perfattr import (
    PreparationError,
    normalize_performance,
    prepare_attribution,
    read_classification_csv,
    read_mapping_csv,
    read_performance_csv,
    select_portfolio,
)
from perfattr._schemas import PREPARED_REQUIRED_COLUMNS
from perfattr.classification import _normalize_classification


def _write(path: Path, contents: str) -> Path:
    """Write one UTF-8 test fixture and return its path."""
    path.write_text(contents, encoding="utf-8")
    return path


def _performance_master() -> pd.DataFrame:
    """Return two independent code streams with repeated keys and unequal date coverage."""
    return pd.DataFrame(
        [
            ("1", "2024-01-01", "2024-01-31", "007", 1.0, 0.02, "Other"),
            ("01", "2024-02-01", "2024-02-29", "007", 1.0, 0.03, "Seven"),
            (" 01 ", "2024-01-01", "2024-01-31", "008", 0.2, 0.0, "Eight"),
            ("01", "2024-01-01", "2024-01-31", "FEE", 0.0, np.nan, "Fee"),
            ("01", "2024-01-01", "2024-01-31", " 007 ", 0.8, 0.05, "Seven"),
        ],
        columns="portfolio_code from_date thru_date identifier weight return name".split(),
        index=pd.Index([5, 5, 2, 2, 5], name="portfolio_code"),
    )


@pytest.mark.parametrize("authoritative", [False, True])
def test_normalize_performance_preserves_master_source_contract(
    tmp_path: Path, authoritative: bool
) -> None:
    """Validate each code and period, preserving source identity and contribution provenance.

    Code 01 has January weights 0.8 + 0.2 + 0 = 1 and February weight 1.
    Code 1 independently has weight 1 in January; the repeated identifier is valid.
    January's returns-only contribution derives to 0.8 * 0.05 = 0.04.
    Supplied contributions 0.041, -0.001 and -0.001 instead total 0.039.
    """
    master = _performance_master()
    master["ignored"] = "drop me"
    if authoritative:
        master["contribution"] = [0.022, 0.03, -0.001, -0.001, 0.041]
    original = master.copy(deep=True)

    result = normalize_performance(master)

    expected = pd.DataFrame(
        {
            "from_date": pd.to_datetime(
                ["2024-01-01"] * 3 + ["2024-02-01", "2024-01-01"]
            ).astype("datetime64[ns]"),
            "thru_date": pd.to_datetime(
                ["2024-01-31"] * 3 + ["2024-02-29", "2024-01-31"]
            ).astype("datetime64[ns]"),
            "identifier": pd.Series(["007", "008", "FEE", "007", "007"], dtype="string[python]"),
            "weight": [0.8, 0.2, 0.0, 1.0, 1.0],
            "return": [0.05, 0.0, np.nan, 0.03, 0.02],
        }
    )
    if authoritative:
        expected["contribution"] = [0.041, -0.001, -0.001, 0.03, 0.022]
    expected["portfolio_code"] = pd.Series(["01"] * 4 + ["1"], dtype="string[python]")
    expected["name"] = pd.Series(["Seven", "Eight", "Fee", "Seven", "Other"])
    pd.testing.assert_frame_equal(result, expected)
    pd.testing.assert_frame_equal(master, original)

    path = tmp_path / "master.csv"
    master.to_csv(path, index=False)
    pd.testing.assert_frame_equal(read_performance_csv(path), expected)

    prepared = prepare_attribution(
        select_portfolio(result, "01"), select_portfolio(result, "01")
    )
    january = prepared.portfolio.loc[
        prepared.portfolio["thru_date"] == pd.Timestamp("2024-01-31")
    ]
    assert january["contribution"].sum() == pytest.approx(0.039 if authoritative else 0.04)
    derived = prepared.reconciliation["check"].eq("derived_contribution").any()
    assert bool(derived) == (not authoritative)

    result.loc[0, "weight"] = 0.0
    pd.testing.assert_frame_equal(master, original)


def test_normalize_performance_rejects_invalid_unselected_code() -> None:
    """An unselected portfolio's 85% weight total must fail whole-master admission."""
    master = _performance_master()
    master.loc[master["portfolio_code"] == "1", "weight"] = 0.85
    before = master.copy(deep=True)

    with pytest.raises(PreparationError, match="portfolio '1'.*weights must sum to 1.0"):
        normalize_performance(master)

    pd.testing.assert_frame_equal(master, before)


def test_normalize_performance_applies_tolerance_to_each_master_stream() -> None:
    """A rounded unselected stream is admitted only at the requested tolerance."""
    master = _performance_master()
    master.loc[master["portfolio_code"] == "1", "weight"] = 0.9999999999

    with pytest.raises(PreparationError, match="portfolio '1'.*weights must sum to 1.0"):
        normalize_performance(master)

    result = normalize_performance(master, reconciliation_tolerance=5e-9)

    assert len(result) == len(master)
    assert result.loc[result["portfolio_code"] == "1", "weight"].iloc[0] == 0.9999999999


def test_normalize_performance_rejects_overlapping_periods_within_a_code() -> None:
    """Periods may overlap across codes, but never within one normalized code."""
    master = _performance_master()
    master.loc[master["thru_date"] == "2024-02-29", "from_date"] = "2024-01-15"

    with pytest.raises(PreparationError, match="portfolio '01'.*overlapping source periods"):
        normalize_performance(master)


def test_normalize_ordinary_performance_uses_source_tolerance_and_ignores_index() -> None:
    """An ordinary stream retains supplied columns and accepts only approved rounding."""
    frame = pd.DataFrame(
        {
            "from_date": ["2024-01-01", "2024-01-01"],
            "thru_date": ["2024-01-31", "2024-01-31"],
            "identifier": ["B", "A"],
            "weight": [0.4999999999, 0.4999999999],
            "return": [0.02, 0.01],
        },
        index=pd.Index([3, 3], name="thru_date"),
    )
    with pytest.raises(PreparationError, match="weights must sum to 1.0"):
        normalize_performance(frame)

    result = normalize_performance(frame, reconciliation_tolerance=5e-9)

    assert list(result.columns) == ["from_date", "thru_date", "identifier", "weight", "return"]
    assert list(result["identifier"]) == ["A", "B"]
    assert list(result["weight"]) == [0.4999999999, 0.4999999999]
    assert list(result["return"]) == [0.01, 0.02]
    assert result.index.equals(pd.RangeIndex(2))


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("weight", "1.0", "weight.*must contain numbers"),
        ("portfolio_code", 1, "portfolio_code.*must contain non-null strings"),
        ("from_date", 20240101, "from_date.*must contain dates"),
    ],
)
def test_normalize_performance_rejects_noncanonical_typed_values(
    column: str, value: str | int, message: str
) -> None:
    """Typed DataFrame admission must use the existing numeric, identity and date rules."""
    master = _performance_master()
    master[column] = value

    with pytest.raises(PreparationError, match=message):
        normalize_performance(master)


def test_normalize_performance_rejects_duplicate_columns() -> None:
    """Reject duplicate labels before attempting to group portfolio codes."""
    master = _performance_master()
    duplicate = pd.concat([master, master[["portfolio_code"]]], axis=1)

    with pytest.raises(PreparationError, match="duplicate column labels"):
        normalize_performance(duplicate)


def test_normalize_performance_rejects_nonflat_columns() -> None:
    """Partial MultiIndex labels are not canonical source column labels."""
    master = _performance_master()
    master.columns = pd.MultiIndex.from_tuples([(column, "value") for column in master.columns])

    with pytest.raises(PreparationError, match="flat column labels"):
        normalize_performance(master)


@pytest.mark.parametrize("is_master", [False, True], ids=["ordinary", "master"])
@pytest.mark.parametrize(
    "metadata", [np.array([1, 2]), Lock()], ids=["array", "noncopyable"]
)
def test_normalize_performance_ignores_frame_attributes(
    is_master: bool, metadata: object
) -> None:
    """Ignore frame attributes during source admission, preserving caller metadata."""
    performance = _performance_master()
    if not is_master:
        performance = select_portfolio(performance, "01").drop(columns="portfolio_code")
    expected = normalize_performance(performance)
    performance.attrs["metadata"] = metadata

    result = normalize_performance(performance)

    pd.testing.assert_frame_equal(result, expected)
    assert result.attrs == {}
    assert performance.attrs["metadata"] is metadata


def test_normalize_performance_rejects_empty_and_non_dataframe_input() -> None:
    """Reject empty masters and inputs outside the typed public boundary."""
    with pytest.raises(PreparationError, match="must contain performance rows"):
        normalize_performance(_performance_master().iloc[:0])
    with pytest.raises(TypeError, match="must be a pandas DataFrame"):
        normalize_performance(cast(Any, []))


@pytest.mark.parametrize(
    ("tolerance", "error_type"),
    [(0.0, PreparationError), (np.nan, PreparationError), (True, TypeError)],
)
def test_normalize_performance_rejects_invalid_tolerance(
    tolerance: float, error_type: type[Exception]
) -> None:
    """Admission retains the shared positive, finite and nonboolean tolerance contract."""
    with pytest.raises(error_type, match="reconciliation_tolerance"):
        normalize_performance(_performance_master(), reconciliation_tolerance=tolerance)


def test_performance_reader_preserves_master_file_identities_and_provenance(
    tmp_path: Path,
) -> None:
    """A normalized multi-portfolio file should retain codes and leading zeroes.

    The same source-period key is valid in two portfolios because each code is a
    separate performance stream. Literal ``NA`` is an identifier, not an inferred
    missing value. The absent contribution column remains absent so later preparation
    records that contribution was derived from weights and returns.
    """
    path = _write(
        tmp_path / "performance.csv",
        "portfolio_code,from_date,thru_date,identifier,weight,return,name,ignored\n"
        "002,2024-01-01,2024-01-31,NA,1.0,0.03,Second,drop me\n"
        "001,2024-01-01,2024-01-31,0007,1.0,0.02,First,drop me\n",
    )

    performance = read_performance_csv(path)

    expected_columns = [
        *PREPARED_REQUIRED_COLUMNS[:-1],
        "portfolio_code",
        "name",
    ]
    assert list(performance.columns) == expected_columns
    assert list(performance["portfolio_code"]) == ["001", "002"]
    assert list(performance["identifier"]) == ["0007", "NA"]
    assert "contribution" not in performance.columns
    assert "quantity_of_days" not in performance.columns
    assert performance["from_date"].dtype == np.dtype("datetime64[ns]")
    assert performance["weight"].dtype == np.dtype("float64")


def test_loaded_master_file_selects_and_prepares_without_losing_derivation(
    tmp_path: Path,
) -> None:
    """Canonical loading should compose with selection and preparation directly."""
    path = _write(
        tmp_path / "master.csv",
        "portfolio_code,from_date,thru_date,identifier,weight,return\n"
        "P,2024-01-01,2024-01-31,ASSET,1.0,0.02\n"
        "B,2024-01-01,2024-01-31,ASSET,1.0,0.01\n",
    )
    master = read_performance_csv(path)

    prepared = prepare_attribution(
        select_portfolio(master, "P"),
        select_portfolio(master, "B"),
    )

    assert prepared.portfolio.loc[0, "contribution"] == 0.02
    assert prepared.benchmark.loc[0, "contribution"] == 0.01
    derived = prepared.reconciliation.loc[
        prepared.reconciliation["check"] == "derived_contribution"
    ]
    assert list(derived["side"]) == ["portfolio", "benchmark"]


def test_performance_reader_preserves_authoritative_fee_contribution(
    tmp_path: Path,
) -> None:
    """Blank return should remain null for a zero-weight authoritative fee row."""
    path = _write(
        tmp_path / "authoritative.csv",
        "from_date,thru_date,identifier,weight,return,contribution\n"
        "2024-02-01,2024-02-29,ASSET,1.0,0.05,0.051\n"
        "2024-02-01,2024-02-29,FEE,0.0,,-0.001\n",
    )

    performance = read_performance_csv(path)
    prepared = prepare_attribution(performance, performance)

    fee = performance.loc[performance["identifier"] == "FEE"].iloc[0]
    assert pd.isna(fee["return"])
    assert fee["contribution"] == -0.001
    assert "derived_contribution" not in set(prepared.reconciliation["check"])


def test_performance_reader_ignores_blank_records(tmp_path: Path) -> None:
    """Empty and whitespace-only CSV records should be harmless."""
    path = _write(
        tmp_path / "blank_rows.csv",
        ",,,,\nfrom_date,thru_date,identifier,weight,return\n , , , , \n"
        "2024-01-01,2024-01-31,A,1.0,0.02\n\n",
    )

    performance = read_performance_csv(path)

    assert len(performance) == 1
    assert performance.loc[0, "identifier"] == "A"


def test_performance_reader_accepts_an_explicit_host_tolerance(tmp_path: Path) -> None:
    """A host may preserve a documented looser source-weight acceptance policy."""
    path = _write(
        tmp_path / "rounded_weights.csv",
        "from_date,thru_date,identifier,weight,return\n"
        "2024-01-01,2024-01-31,A,0.4999999999,0.01\n"
        "2024-01-01,2024-01-31,B,0.4999999999,0.02\n",
    )

    with pytest.raises(PreparationError, match="weights must sum to 1.0"):
        read_performance_csv(path)

    performance = read_performance_csv(path, reconciliation_tolerance=5e-9)

    assert len(performance) == 2


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        pytest.param("", "must contain a header row", id="empty"),
        pytest.param(
            "from_date,thru_date,identifier,weight,weight,return\n"
            "2024-01-01,2024-01-31,A,1.0,1.0,0.02\n",
            "duplicate column labels",
            id="duplicate-header",
        ),
        pytest.param(
            "from_date,thru_date,identifier,weight\n"
            "2024-01-01,2024-01-31,A,1.0\n",
            "missing required columns: return",
            id="missing-required-column",
        ),
        pytest.param(
            "from_date,thru_date,identifier,weight,return\n"
            "2024-01-01,2024-01-31,A,not-a-number,0.02\n",
            "weight.*invalid number",
            id="invalid-number",
        ),
        pytest.param(
            "from_date,thru_date,identifier,weight,return\n"
            "2024-01-01,2024-01-31,A,1.0,0.02,extra\n",
            "row 2 must contain 5 columns; received 6",
            id="extra-field",
        ),
        pytest.param(
            "portfolio_code,from_date,thru_date,identifier,weight,return\n"
            "GOOD,2024-01-01,2024-01-31,A,1.0,0.02\n"
            "BAD,2024-01-01,2024-01-31,A,0.9,0.02\n",
            "portfolio 'BAD'.*weights must sum to 1.0",
            id="invalid-stream-in-master",
        ),
    ],
)
def test_performance_reader_rejects_invalid_csv_contracts(
    tmp_path: Path,
    contents: str,
    message: str,
) -> None:
    """Malformed structure or invalid performance data should fail explicitly."""
    path = _write(tmp_path / "invalid.csv", contents)

    with pytest.raises(PreparationError, match=message):
        read_performance_csv(path)


def test_mapping_reader_trims_deduplicates_and_preserves_leading_zeroes(
    tmp_path: Path,
) -> None:
    """Headerless mapping rows should normalize exactly like in-memory mappings."""
    path = _write(
        tmp_path / "mapping.csv",
        " A , EQ \n"
        "\n"
        "A,EQ\n"
        "001,010\n",
    )

    mapping = read_mapping_csv(path)

    expected = pd.DataFrame(
        {
            "identifier": pd.Series(["001", "A"], dtype="string[python]"),
            "classification_identifier": pd.Series(
                ["010", "EQ"], dtype="string[python]"
            ),
        }
    )
    pd.testing.assert_frame_equal(mapping, expected)


def test_empty_mapping_csv_returns_a_valid_empty_mapping(tmp_path: Path) -> None:
    """A file containing only blank records should represent an identity mapping."""
    path = _write(tmp_path / "empty_mapping.csv", "\n,\n\n")

    mapping = read_mapping_csv(path)

    assert mapping.empty
    assert list(mapping.columns) == ["identifier", "classification_identifier"]
    assert all(str(mapping[column].dtype) == "string" for column in mapping.columns)


def test_effective_mapping_reader_normalizes_deduplicates_and_sorts(
    tmp_path: Path,
) -> None:
    """Four-column rows should produce the canonical effective-dated mapping.

    The deliberately reversed input order and repeated January assignment prove that
    CSV loading delegates to the same deterministic normalization contract as an
    in-memory mapping. Leading zeroes remain identity text, while dates become pandas
    timestamps for exact inclusive-period comparisons during preparation.
    """
    path = _write(
        tmp_path / "effective_mapping.csv",
        "2024-02-01,2024-02-29,A,FI\n"
        "2024-01-01,2024-01-31, A , EQ \n"
        "2024-01-01,2024-01-31,A,EQ\n"
        "2024-01-01,2024-12-31,001,010\n",
    )

    mapping = read_mapping_csv(path)

    expected = pd.DataFrame(
        {
            "from_date": pd.Series(
                pd.to_datetime(["2024-01-01", "2024-01-01", "2024-02-01"]),
                dtype="datetime64[ns]",
            ),
            "thru_date": pd.Series(
                pd.to_datetime(["2024-12-31", "2024-01-31", "2024-02-29"]),
                dtype="datetime64[ns]",
            ),
            "identifier": pd.Series(["001", "A", "A"], dtype="string[python]"),
            "classification_identifier": pd.Series(
                ["010", "EQ", "FI"], dtype="string[python]"
            ),
        }
    )
    pd.testing.assert_frame_equal(mapping, expected)


def test_mapping_reader_rejects_conflicts_and_wrong_field_counts(
    tmp_path: Path,
) -> None:
    """Static conflicts and every unsupported width class must fail explicitly."""
    conflict = _write(tmp_path / "conflict.csv", "A,EQ\nA,FI\n")
    unsupported = [
        (_write(tmp_path / "one.csv", "A\n"), 1),
        (_write(tmp_path / "three.csv", "A,EQ,EXTRA\n"), 3),
        (_write(tmp_path / "five.csv", "2024-01-01,2024-01-31,A,EQ,EXTRA\n"), 5),
    ]

    with pytest.raises(PreparationError, match="multiple classifications.*A"):
        read_mapping_csv(conflict)
    for path, width in unsupported:
        with pytest.raises(
            PreparationError,
            match=rf"two or four columns; received {width}",
        ):
            read_mapping_csv(path)


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param("A,EQ\n2024-01-01,2024-01-31,A,EQ\n", id="static-then-effective"),
        pytest.param("2024-01-01,2024-01-31,A,EQ\nA,EQ\n", id="effective-then-static"),
    ],
)
def test_mapping_reader_rejects_mixed_supported_widths(
    tmp_path: Path,
    contents: str,
) -> None:
    """One canonical file cannot mix static pairs with dated assignments."""
    path = _write(tmp_path / "mixed_mapping.csv", contents)

    with pytest.raises(PreparationError, match="uses mixed column counts; row 2"):
        read_mapping_csv(path)


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(
            "identifier,classification_identifier\nA,EQ\n",
            id="static-header",
        ),
        pytest.param(
            "from_date,thru_date,identifier,classification_identifier\n"
            "2024-01-01,2024-01-31,A,EQ\n",
            id="effective-header",
        ),
    ],
)
def test_mapping_reader_rejects_headers(tmp_path: Path, contents: str) -> None:
    """Both canonical mapping forms are deliberately headerless."""
    path = _write(tmp_path / "header.csv", contents)

    with pytest.raises(PreparationError, match="mapping CSV must be headerless"):
        read_mapping_csv(path)


def test_effective_mapping_reader_rejects_invalid_values(tmp_path: Path) -> None:
    """Four-column loading must apply the full effective-interval value contract."""
    path = _write(
        tmp_path / "invalid_effective_mapping.csv",
        "not-a-date,2024-01-31,A,EQ\n",
    )

    with pytest.raises(PreparationError, match="from_date.*invalid date"):
        read_mapping_csv(path)


def test_classification_reader_normalizes_metadata_and_quoted_commas(
    tmp_path: Path,
) -> None:
    """Display names may contain CSV-quoted commas and exact duplicates collapse."""
    path = _write(
        tmp_path / "classification.csv",
        ' EQ ,"Equity, US"\nEQ,"Equity, US"\nFI, Fixed Income \n',
    )

    classification = read_classification_csv(path)

    expected = pd.DataFrame(
        {
            "classification_identifier": pd.Series(
                ["EQ", "FI"], dtype="string[python]"
            ),
            "classification_name": pd.Series(
                ["Equity, US", "Fixed Income"], dtype="string[python]"
            ),
        }
    )
    pd.testing.assert_frame_equal(classification, expected)


def test_classification_reader_rejects_a_header(tmp_path: Path) -> None:
    """The canonical classification shape is headerless, like the mapping shape.

    Treating the conventional field names as an ordinary metadata row would create a
    phantom classification. The reader must reject that ambiguity before returning
    normalized display data.
    """
    path = _write(
        tmp_path / "classification_with_header.csv",
        "classification_identifier,classification_name\nEQ,Equity\n",
    )

    with pytest.raises(PreparationError, match="classification CSV must be headerless"):
        read_classification_csv(path)


def test_classification_reader_rejects_conflicting_or_blank_metadata(
    tmp_path: Path,
) -> None:
    """Classification identity and display names must be nonblank and one-to-one."""
    conflict = _write(tmp_path / "conflict.csv", "EQ,Equity\nEQ,Stocks\n")
    blank = _write(tmp_path / "blank.csv", "EQ, \n")

    with pytest.raises(PreparationError, match="multiple names.*EQ"):
        read_classification_csv(conflict)
    with pytest.raises(PreparationError, match="classification_name.*empty string"):
        read_classification_csv(blank)


def test_empty_classification_csv_returns_empty_metadata(tmp_path: Path) -> None:
    """Blank classification records should produce a typed empty metadata frame."""
    path = _write(tmp_path / "empty_classification.csv", "\n,\n")

    classification = read_classification_csv(path)

    assert classification.empty
    assert list(classification.columns) == [
        "classification_identifier",
        "classification_name",
    ]


def test_classification_normalization_requires_exact_dataframe_schema() -> None:
    """The reusable metadata validator should reject wrong types and extra columns."""
    with pytest.raises(TypeError, match="must be a pandas DataFrame"):
        _normalize_classification(cast(pd.DataFrame, []))
    with pytest.raises(PreparationError, match="unexpected columns: extra"):
        _normalize_classification(
            pd.DataFrame(
                {
                    "classification_identifier": ["EQ"],
                    "classification_name": ["Equity"],
                    "extra": [1],
                }
            )
        )


@pytest.mark.parametrize(
    ("path_value", "error_type", "message"),
    [
        pytest.param("", PreparationError, "path must not be blank", id="empty"),
        pytest.param("   ", PreparationError, "path must not be blank", id="blank"),
        pytest.param(
            "missing.csv",
            PreparationError,
            "existing local regular file",
            id="missing",
        ),
        pytest.param(
            "https://example.com/mapping.csv",
            PreparationError,
            "local file, not a URL",
            id="url",
        ),
        pytest.param(
            io.StringIO("A,EQ"),
            TypeError,
            "string or os.PathLike",
            id="file-like",
        ),
        pytest.param(
            b"mapping.csv",
            TypeError,
            "string or os.PathLike",
            id="bytes",
        ),
    ],
)
def test_readers_reject_nonlocal_or_invalid_paths(
    path_value: Any,
    error_type: type[Exception],
    message: str,
) -> None:
    """Readers must accept only string-compatible paths to local regular files."""
    with pytest.raises(error_type, match=message):
        read_mapping_csv(cast(str | os.PathLike[str], path_value))


def test_readers_reject_directories_and_invalid_utf8(tmp_path: Path) -> None:
    """Directories and files outside the UTF-8 contract should fail before parsing."""
    invalid_utf8 = tmp_path / "invalid.csv"
    invalid_utf8.write_bytes(b"A,\xff\n")

    with pytest.raises(PreparationError, match="existing local regular file"):
        read_classification_csv(tmp_path)
    with pytest.raises(PreparationError, match="readable UTF-8 CSV"):
        read_mapping_csv(invalid_utf8)


def test_mapping_reader_rejects_malformed_csv_quoting(tmp_path: Path) -> None:
    """An unterminated quoted field should fail under strict canonical parsing."""
    malformed = _write(tmp_path / "malformed.csv", 'A,"EQ\n')

    with pytest.raises(PreparationError, match="readable UTF-8 CSV"):
        read_mapping_csv(malformed)


@pytest.mark.parametrize(
    ("contents", "replacement"),
    [
        pytest.param("A,EQ\n", "A,FI\n", id="static"),
        pytest.param(
            "2024-01-01,2024-01-31,A,EQ\n",
            "2024-01-01,2024-01-31,A,FI\n",
            id="effective",
        ),
    ],
)
def test_mapping_reader_returns_owned_data_and_closes_the_file(
    tmp_path: Path,
    contents: str,
    replacement: str,
) -> None:
    """Both mapping forms should be owned and leave their source file reusable."""
    path = _write(tmp_path / "mapping.csv", contents)

    first = read_mapping_csv(path)
    first.loc[0, "classification_identifier"] = "CHANGED"
    path.write_text(replacement, encoding="utf-8")
    second = read_mapping_csv(path)

    assert first.loc[0, "classification_identifier"] == "CHANGED"
    assert second.loc[0, "classification_identifier"] == "FI"
