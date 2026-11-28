
from __future__ import annotations

import hashlib
import json
import logging
from statistics import mean

import pandas as pd

from app.services.document_processor.column_converter import convert_column
from app.services.document_processor.column_signature import ColumnSignature


logger = logging.getLogger(__name__)


class LogicalTable:
    """Represents an independent logical table."""

    def __init__(self, physical_table_serialized: str):
        physical_table = json.loads(physical_table_serialized)

        # Initialize table properties from the serialized data.
        self._headers = physical_table["headers"]
        self._headers_extras = physical_table["headers_extras"]
        self._data = physical_table["data"]
        self._source_tables = physical_table["source_tables"]

        # Initialize cached properties.
        self._df = None
        self._signatures = None
        self._typed_df = None
        self._serialized = None
        self._id = None

    def _invalidate_cache(self) -> None:
        """Invalidate cached properties after the table is modified."""
        self._df = None
        self._signatures = None
        self._typed_df = None
        self._serialized = None
        self._id = None

    @property
    def serialized(self) -> str:
        """Return the cached JSON representation."""
        if self._serialized is None:
            self._serialized = json.dumps({
                "headers": self._headers,
                "headers_extras": self._headers_extras,
                "data": self._data,
                "source_tables": self._source_tables,
            })

        return self._serialized

    @property
    def id(self) -> str:
        """Generate and cache a deterministic ID from table content."""
        if self._id is None:
            content = json.dumps(
                [self._headers, self._data],
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )
            self._id = hashlib.sha256(content.encode("utf-8")).hexdigest()

        return self._id

    @property
    def headers(self) -> list[str]:
        """Return the column headers."""
        return self._headers

    @property
    def headers_extras(self) -> list[str]:
        """Return additional header information, such as full-width headings."""
        return self._headers_extras

    @property
    def data(self) -> list[list]:
        """Return the table's underlying row data."""
        return self._data

    @property
    def row_count(self) -> int:
        """Return the number of data rows."""
        return len(self._data)

    @property
    def column_count(self) -> int:
        """Derive the column count from the first data row."""
        return len(self._data[0]) if self._data else 0

    @property
    def source_tables(self) -> list[dict]:
        """Return all physical tables contributing to this logical table."""
        return self._source_tables

    @property
    def pages(self) -> dict[str, list[int]]:
        """Return page numbers grouped by their source PDF."""
        pages_by_pdf = {}

        for table in self._source_tables:
            pages_by_pdf.setdefault(table["pdf_name"], []).append(table["page"])

        return pages_by_pdf

    @staticmethod
    def _format_page_ranges(pages: list[int]) -> str:
        """Format consecutive page numbers as ranges."""
        ranges = []

        for page in sorted(set(pages)):
            if ranges and page == ranges[-1][1] + 1:
                ranges[-1][1] = page
            else:
                ranges.append([page, page])

        return ", ".join(
            str(start) if start == end else f"{start}-{end}"
            for start, end in ranges
        )

    @property
    def pages_display(self) -> str:
        """Return display-friendly page ranges grouped by source PDF."""
        return "\n".join(
            f"{pdf_name}: {self._format_page_ranges(pages)}"
            for pdf_name, pages in self.pages.items()
        )

    @property
    def df(self) -> pd.DataFrame:
        """Build the DataFrame only when first requested."""
        if self._df is None:
            self._df = pd.DataFrame(
                self._data,
                columns=self._headers if self._headers else None,
            )

        return self._df

    @property
    def signatures(self) -> list[ColumnSignature]:
        """Generate and cache a signature for each column when first requested."""
        if self._signatures is None:
            columns = zip(*self._data)

            self._signatures = [
                ColumnSignature(list(column))
                for column in columns
            ]

        return self._signatures

    @property
    def typed_df(self) -> pd.DataFrame:
        """Build and cache a DataFrame with converted column data types."""
        # Convert columns only if the typed DataFrame has not been built yet.
        if self._typed_df is None:

            # Convert each column using its corresponding ColumnSignature.
            converted_columns = [
                convert_column(
                    self.df.iloc[:, index],  # Get the original column by position.
                    signature,               # Pass its detected datatype distribution.
                )
                for index, signature in enumerate(self.signatures)
            ]

            if converted_columns:
                # Combine the converted Series into a single DataFrame.
                self._typed_df = pd.concat(converted_columns, axis=1)

                # Restore the original column names.
                self._typed_df.columns = self.df.columns

            else:
                # Handle tables with no columns.
                self._typed_df = self.df.copy()

        # Return the cached typed DataFrame.
        return self._typed_df

    def contains(self, table: LogicalTable) -> bool:
        """Check whether another table's data is present in this table."""
        return any(
            self.data[i:i + table.row_count] == table.data
            for i in range(self.row_count - table.row_count + 1)
        )

    def find_continuation_overlap(self, table: LogicalTable) -> int:
        """Return the largest suffix-prefix overlap for table continuation."""
        for size in range(min(self.row_count, table.row_count), 0, -1):
            if self.data[-size:] == table.data[:size]:
                return size

        return 0

    def merge_table(
        self,
        table: LogicalTable,
        overlap_length: int = 0,
    ) -> None:
        """Merge another compatible logical table."""
        # Only tables with identical headers can be merged directly.
        if self.headers != table.headers:
            logger.warning(
                "Cannot merge logical tables with different headers | "
                "Existing sources:\n%s | Incoming sources:\n%s",
                self.pages_display,
                table.pages_display,
            )
            raise ValueError("Cannot merge tables with different headers.")

        rows = table.data[overlap_length:]

        # Ensure every incoming row has the same number of columns.
        if any(len(row) != self.column_count for row in rows):
            logger.warning(
                "Cannot merge rows | Logical table sources:\n%s | "
                "Expected columns: %s",
                self.pages_display,
                self.column_count,
            )
            raise ValueError("Rows contain an unexpected number of columns.")

        # Append the incoming data and track its contributing physical tables.
        self._data.extend(row.copy() for row in rows)
        self._source_tables.extend(table.source_tables)

        # Merge additional headers while preserving order and removing duplicates.
        self._headers_extras = list(dict.fromkeys(
            self._headers_extras + table.headers_extras
        ))

        # Invalidate cached properties because the underlying data has changed.
        self._invalidate_cache()

    def get_similarity(self, candidate_table: LogicalTable) -> float:
        """Calculate average column-signature similarity."""
        existing_pages = self.pages_display
        candidate_pages = candidate_table.pages_display

        # Tables with different column counts cannot be considered compatible.
        if self.column_count != candidate_table.column_count:
            logger.debug(
                "Column count mismatch | "
                "Existing logical table sources:\n%s | "
                "Candidate sources:\n%s | "
                "Existing columns: %s | Candidate columns: %s",
                existing_pages,
                candidate_pages,
                self.column_count,
                candidate_table.column_count,
            )
            return 0.0

        # Avoid calculating similarity when there are no columns to compare.
        if self.column_count == 0:
            return 0.0

        logger.debug(
            "Comparing table signatures\n"
            "  Existing logical table sources:\n%s\n"
            "  Candidate sources:\n%s\n"
            "  Existing headers: %s\n"
            "  Candidate headers: %s",
            existing_pages,
            candidate_pages,
            self.headers,
            candidate_table.headers,
        )

        # Compare corresponding column signatures.
        similarities = [
            existing_signature.compare(candidate_signature, column_index=index,)
            for index, (existing_signature, candidate_signature,) in enumerate(
                zip(self.signatures, candidate_table.signatures)
            )
        ]

        # Use the mean column similarity as the overall signature similarity.
        return mean(similarities)

    def update_headers(
        self,
        headers: list[str],
        headers_extras: list[str] | None = None,
        move_current_to_data: bool = False,
    ) -> None:
        """Update headers and optionally preserve the old headers as data."""
        # Preserve the existing headers as a data row when requested.
        if move_current_to_data and self._headers:
            self._data.insert(0, self._headers.copy())

        # Replace the headers and their additional information.
        self._headers = headers.copy()
        self._headers_extras = (headers_extras or []).copy()

        # Invalidate cached properties because the table structure has changed.
        self._invalidate_cache()

        logger.debug(
            "Logical table headers updated | Sources:\n%s | "
            "Headers: %s | Header extras: %s",
            self.pages_display,
            self._headers,
            self._headers_extras,
        )
