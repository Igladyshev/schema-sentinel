#!/usr/bin/env python3
"""SQL Query Metadata Extractor.

This module parses SQL SELECT queries and extracts structured metadata
including column references, table references, and potential PII indicators.

Uses sqlparse for SQL parsing and Pydantic for data validation.
"""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import sqlparse
import typer
import yaml
from pydantic import BaseModel, Field
from sqlparse.sql import (
    Comparison,
    Function,
    Identifier,
    IdentifierList,
    Parenthesis,
    Token,
    Where,
)
from sqlparse.tokens import DML, Keyword, Name, Wildcard

app = typer.Typer(help="SQL Query Metadata Extractor.")


# =============================================================================
# Pydantic Models
# =============================================================================


class PIIRisk(StrEnum):
    """PII risk classification levels."""

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ParameterReference(BaseModel):
    """Represents a parameter reference in a SQL query.

    Attributes:
        name: The parameter name (without $ prefix).
        default_value: Default value if detected from SET statement.
        source: Where the parameter was detected ('set_statement' or 'query_reference').
    """

    name: str
    default_value: str | None = None
    source: str = "query_reference"

    def __repr__(self) -> str:
        """Return a string representation for debugging."""
        parts = [f"name={self.name!r}"]
        if self.default_value:
            parts.append(f"default_value={self.default_value!r}")
        parts.append(f"source={self.source!r}")
        return f"ParameterReference({', '.join(parts)})"


class ColumnReference(BaseModel):
    """Represents a column reference in a SQL query.

    Attributes:
        name: The actual column name (not the alias).
        source_table: The source table/alias if qualified (e.g., t.col).
        expression: The full expression if computed (e.g., SUM(amount)).
        alias: The output alias if present (e.g., AS total_amount).
        pii_risk: Detected PII risk level based on column name patterns.
    """

    name: str
    source_table: str | None = None
    expression: str | None = None
    alias: str | None = None
    pii_risk: PIIRisk = PIIRisk.NONE

    def __repr__(self) -> str:
        """Return a string representation for debugging."""
        parts = [f"name={self.name!r}"]
        if self.source_table:
            parts.append(f"source_table={self.source_table!r}")
        if self.expression:
            parts.append(f"expression={self.expression!r}")
        if self.alias:
            parts.append(f"alias={self.alias!r}")
        if self.pii_risk != PIIRisk.NONE:
            parts.append(f"pii_risk={self.pii_risk.value!r}")
        return f"ColumnReference({', '.join(parts)})"


class TableReference(BaseModel):
    """Represents a table reference in a SQL query.

    Attributes:
        name: The fully qualified table name (database.schema.table).
        alias: The table alias if present.
        database: The database name if qualified.
        schema_name: The schema name if qualified.
        table: The base table name.
        join_type: The join type if part of a JOIN clause (e.g., LEFT, INNER).
    """

    name: str
    alias: str | None = None
    database: str | None = None
    schema_name: str | None = None
    table: str
    join_type: str | None = None

    def __repr__(self) -> str:
        """Return a string representation for debugging."""
        parts = [f"name={self.name!r}", f"table={self.table!r}"]
        if self.alias:
            parts.append(f"alias={self.alias!r}")
        if self.database:
            parts.append(f"database={self.database!r}")
        if self.schema_name:
            parts.append(f"schema_name={self.schema_name!r}")
        if self.join_type:
            parts.append(f"join_type={self.join_type!r}")
        return f"TableReference({', '.join(parts)})"


class TempTableDefinition(BaseModel):
    """Represents a temporary table created in the SQL script.

    Attributes:
        name: The fully qualified temp table name.
        columns: List of column references in the SELECT that populates this table.
        source_tables: List of table references used to build this temp table.
        has_aggregation: Whether the populating query uses aggregation.
        has_window_functions: Whether the populating query uses window functions.
    """

    name: str
    columns: list[ColumnReference] = Field(default_factory=list)
    source_tables: list[TableReference] = Field(default_factory=list)
    has_aggregation: bool = False
    has_window_functions: bool = False

    def __repr__(self) -> str:
        """Return a string representation for debugging."""
        return (
            f"TempTableDefinition(name={self.name!r}, "
            f"columns={len(self.columns)}, source_tables={len(self.source_tables)})"
        )


class QueryMetadata(BaseModel):
    """Complete metadata extracted from a SQL query.

    Attributes:
        source_path: Path to the SQL file (if provided).
        parameters: List of parameter references detected in the query.
        tables: List of table references in FROM/JOIN clauses.
        temp_tables: List of temporary tables created in the script.
        columns: List of column references in the final SELECT clause.
        pii_columns: List of column names flagged as potential PII.
        has_aggregation: Whether the query uses aggregate functions.
        has_cte: Whether the query uses Common Table Expressions (WITH).
        has_subquery: Whether the query contains subqueries.
        has_window_functions: Whether the query uses window functions.
    """

    source_path: str | None = None
    parameters: list[ParameterReference] = Field(default_factory=list)
    tables: list[TableReference] = Field(default_factory=list)
    temp_tables: list[TempTableDefinition] = Field(default_factory=list)
    columns: list[ColumnReference] = Field(default_factory=list)
    pii_columns: list[str] = Field(default_factory=list)
    has_aggregation: bool = False
    has_cte: bool = False
    has_subquery: bool = False
    has_window_functions: bool = False

    def __repr__(self) -> str:
        """Return a string representation for debugging."""
        features = []
        if self.has_aggregation:
            features.append("aggregation")
        if self.has_window_functions:
            features.append("window_functions")
        if self.has_cte:
            features.append("cte")
        if self.has_subquery:
            features.append("subquery")
        features_str = ", ".join(features) if features else "none"
        return (
            f"QueryMetadata(columns={len(self.columns)}, tables={len(self.tables)}, "
            f"parameters={len(self.parameters)}, temp_tables={len(self.temp_tables)}, "
            f"features=[{features_str}], pii_columns={self.pii_columns})"
        )


class PIIConfig(BaseModel):
    """Configuration for PII detection.

    Attributes:
        high_risk_keywords: Keywords indicating high PII risk.
        medium_risk_keywords: Keywords indicating medium PII risk.
        low_risk_keywords: Keywords indicating low PII risk.
        case_sensitive: Whether keyword matching is case-sensitive.
    """

    high_risk_keywords: list[str] = Field(default_factory=list)
    medium_risk_keywords: list[str] = Field(default_factory=list)
    low_risk_keywords: list[str] = Field(default_factory=list)
    case_sensitive: bool = False

    def __repr__(self) -> str:
        """Return a string representation for debugging."""
        return (
            f"PIIConfig(high={len(self.high_risk_keywords)}, "
            f"medium={len(self.medium_risk_keywords)}, "
            f"low={len(self.low_risk_keywords)}, "
            f"case_sensitive={self.case_sensitive})"
        )


# =============================================================================
# Default PII Keywords
# =============================================================================

DEFAULT_PII_CONFIG = PIIConfig(
    high_risk_keywords=[
        "ssn",
        "social_security",
        "tax_id",
        "taxid",
        "passport",
        "drivers_license",
        "dl_number",
        "credit_card",
        "cc_number",
        "card_number",
        "cvv",
        "pin",
        "bank_account",
        "routing_number",
        "iban",
        "last4ssn",
        "ssn_last4",
    ],
    medium_risk_keywords=[
        "email",
        "phone",
        "mobile",
        "cell",
        "address",
        "street",
        "city",
        "zip",
        "postal",
        "dob",
        "birth_date",
        "birthdate",
        "date_of_birth",
        "age",
        "gender",
        "ip_address",
        "mac_address",
        "device_id",
    ],
    low_risk_keywords=[
        "first_name",
        "last_name",
        "full_name",
        "middle_name",
        "maiden_name",
        "display_name",
        "username",
        "user_name",
        "user_id",
        "customer_id",
        "account_id",
        "member_id",
    ],
    case_sensitive=False,
)


# =============================================================================
# SQL Parser Implementation
# =============================================================================


class SQLQueryAnalyzer:
    """Analyzes SQL SELECT queries and extracts metadata.

    How it works:
        1. Parses the SQL using sqlparse to get a token tree
        2. Identifies SELECT columns, FROM tables, JOIN clauses
        3. Detects aggregations, window functions, CTEs, subqueries
        4. Scans column names for PII keywords using configurable patterns

    Attributes:
        pii_config: Configuration for PII keyword detection.
    """

    # Aggregate function names for detection
    AGGREGATE_FUNCTIONS = frozenset(
        {
            "COUNT",
            "SUM",
            "AVG",
            "MIN",
            "MAX",
            "GROUP_CONCAT",
            "LISTAGG",
            "ARRAY_AGG",
            "STDDEV",
            "VARIANCE",
            "MEDIAN",
            "PERCENTILE_CONT",
            "PERCENTILE_DISC",
            "APPROX_COUNT_DISTINCT",
            "HLL",
        }
    )

    # Window function keywords
    WINDOW_KEYWORDS = frozenset(
        {
            "OVER",
            "PARTITION",
            "ROW_NUMBER",
            "RANK",
            "DENSE_RANK",
            "NTILE",
            "LAG",
            "LEAD",
            "FIRST_VALUE",
            "LAST_VALUE",
            "NTH_VALUE",
        }
    )

    def __init__(
        self,
        pii_config: PIIConfig | None = None,
        default_database: str | None = None,
    ) -> None:
        """Initialize the analyzer with PII configuration.

        Args:
            pii_config: Optional PII detection configuration.
                Uses DEFAULT_PII_CONFIG if not provided.
            default_database: Default database name to use for tables
                that don't have a three-part name (database.schema.table).
        """
        self.pii_config = pii_config or DEFAULT_PII_CONFIG
        self.default_database = default_database

    def analyze(self, sql: str, source_path: str | None = None) -> QueryMetadata:
        """Analyze a SQL script and extract metadata from all statements.

        Args:
            sql: The SQL script string to analyze (may contain multiple statements).
            source_path: Optional path to the SQL file for reference.

        Returns:
            QueryMetadata containing aggregated information from all statements.
        """
        # Normalize and parse the SQL
        normalized_sql = sql.strip()

        # Use sqlparse.parse() to get Statement objects (not split() which returns strings)
        try:
            parsed = sqlparse.parse(normalized_sql)
        except Exception:
            # If parsing fails completely, return empty metadata
            return QueryMetadata(source_path=source_path)

        if not parsed:
            return QueryMetadata(source_path=source_path)

        metadata = QueryMetadata(source_path=source_path)

        # Check for CTE (WITH clause) in the entire script
        metadata.has_cte = self._has_cte(normalized_sql)

        # Extract parameters from the SQL script
        metadata.parameters = self._extract_parameters(normalized_sql)

        # Extract temp table definitions first
        temp_tables = self._extract_temp_tables(normalized_sql)
        metadata.temp_tables = temp_tables

        # Build set of temp table names to exclude from final output tables
        temp_table_names = {t.name.upper() for t in temp_tables}

        # Process all statements in the script (for final SELECT)
        all_columns: list[ColumnReference] = []
        all_tables: list[TableReference] = []
        last_select_columns: list[ColumnReference] = []
        last_select_tables: list[TableReference] = []

        for statement in parsed:
            # Skip empty statements (e.g., from trailing semicolons)
            if not hasattr(statement, "tokens") or not statement.tokens:
                continue
            stmt_str = str(statement).strip()
            if stmt_str == "":
                continue

            # Skip SET statements and CREATE TABLE statements for final output
            stmt_upper = stmt_str.upper()
            if stmt_upper.startswith("SET ") or "CREATE" in stmt_upper[:50]:
                continue

            # Extract components from SELECT statements
            try:
                cols = self._extract_columns(statement)
                tbls = self._extract_tables(statement)
                # Keep track of last SELECT for final output
                if cols:
                    last_select_columns = cols
                    last_select_tables = tbls
                all_columns.extend(cols)
                all_tables.extend(tbls)
            except Exception:
                pass

            # Aggregate boolean flags (True if any statement has the feature)
            try:
                if self._has_aggregation(statement):
                    metadata.has_aggregation = True
                if self._has_window_functions(statement):
                    metadata.has_window_functions = True
                if self._has_subquery(statement):
                    metadata.has_subquery = True
            except Exception:
                pass

        # Use last SELECT's columns/tables as the final output
        # Filter out temp tables from the tables list
        metadata.columns = last_select_columns if last_select_columns else all_columns
        metadata.tables = [
            t
            for t in (last_select_tables if last_select_tables else all_tables)
            if t.name.upper() not in temp_table_names
        ]

        # Identify PII columns from all collected columns
        metadata.pii_columns = self._identify_pii_columns(metadata.columns)

        return metadata

    def _extract_temp_tables(self, sql: str) -> list[TempTableDefinition]:
        """Extract temporary table definitions from CREATE TEMPORARY TABLE statements.

        How it works:
            1. Find all CREATE [OR REPLACE] TEMPORARY TABLE statements
            2. Extract the table name and the AS SELECT/WITH portion
            3. Analyze the SELECT to get columns and source tables
        """
        temp_tables: list[TempTableDefinition] = []

        # Pattern to match CREATE [OR REPLACE] TEMPORARY TABLE name AS
        # Table name can be quoted or unquoted, with schema prefix
        # Query can start with SELECT, WITH (CTE), or be wrapped in parentheses
        # Use [\s\S] to match any character including newlines
        pattern = re.compile(
            r"CREATE\s+(?:OR\s+REPLACE\s+)?TEMPORARY\s+TABLE\s+"
            r"((?:[\w\"'`]+\.)*[\w\"'`]+)\s+AS\s*"
            r"(\(?\s*(?:WITH|SELECT)[\s\S]+?)(?=;\s*(?:CREATE|SELECT|SET|$))",
            re.IGNORECASE,
        )

        for match in pattern.finditer(sql):
            raw_table_name = match.group(1).strip()
            # Clean up quoted table name
            table_name = (
                raw_table_name.replace('"', "").replace("'", "").replace("`", "")
            )
            select_sql = match.group(2).strip()

            # Remove outer parentheses if present
            if select_sql.startswith("(") and select_sql.endswith(")"):
                select_sql = select_sql[1:-1].strip()

            # Parse the SELECT/WITH statement
            try:
                parsed = sqlparse.parse(select_sql)
                if not parsed:
                    continue

                statement = parsed[0]
                columns = self._extract_columns(statement)
                tables = self._extract_tables(statement)
                has_agg = self._has_aggregation(statement)
                has_window = self._has_window_functions(statement)

                # Apply default database to table name if needed
                full_name = table_name
                if self.default_database and table_name.count(".") < 2:
                    full_name = f"{self.default_database}.{table_name}"

                temp_tables.append(
                    TempTableDefinition(
                        name=full_name,
                        columns=columns,
                        source_tables=tables,
                        has_aggregation=has_agg,
                        has_window_functions=has_window,
                    )
                )
            except Exception:
                # If parsing fails, still record the temp table with minimal info
                full_name = table_name
                if self.default_database and table_name.count(".") < 2:
                    full_name = f"{self.default_database}.{table_name}"
                temp_tables.append(TempTableDefinition(name=full_name))

        return temp_tables

    def _extract_parameters(self, sql: str) -> list[ParameterReference]:
        """Extract parameter references from the SQL script.

        How it works:
            1. Find SET statements that define session variables with template parameters
               (e.g., SET FromDt = '$From_date'::timestamp_ntz)
            2. Find standalone template parameters in the form '$ParameterName'
            3. Find session variable references ($VarName) that are defined in SET statements
            4. Deduplicate and return unique parameters

        Parameters are detected in two forms:
            - Template parameters: '$From_date', '$To_date', '$DomainCd' (inside quotes)
            - Session variables: $FromDt, $ToDt (defined by SET statements)
        """
        parameters: list[ParameterReference] = []
        seen_params: set[str] = set()

        # Pattern 1: Extract template parameters from SET statements
        # Matches: SET VarName = '$ParamName'::type or SET VarName = '$ParamName'
        set_pattern = re.compile(
            r"SET\s+(\w+)\s*=\s*'\$(\w+)'(?:::\w+)?",
            re.IGNORECASE,
        )

        for match in set_pattern.finditer(sql):
            _session_var = match.group(
                1
            )  # e.g., FromDt (unused but kept for documentation)
            template_param = match.group(2)  # e.g., From_date

            # Add the template parameter (the actual input parameter)
            if template_param not in seen_params:
                parameters.append(
                    ParameterReference(
                        name=template_param,
                        default_value=None,
                        source="set_statement",
                    )
                )
                seen_params.add(template_param)

        # Pattern 2: Find standalone template parameters in quotes: '$ParamName'
        # These are parameters that appear directly in queries without SET statements
        template_pattern = re.compile(r"'\$(\w+)'")

        for match in template_pattern.finditer(sql):
            param_name = match.group(1)
            if param_name not in seen_params:
                parameters.append(
                    ParameterReference(
                        name=param_name,
                        default_value=None,
                        source="query_reference",
                    )
                )
                seen_params.add(param_name)

        # Pattern 3: Find parameters used with ::int or other type casts: '$ParamName'::int
        cast_pattern = re.compile(r"'\$(\w+)'::(\w+)")

        for match in cast_pattern.finditer(sql):
            param_name = match.group(1)
            if param_name not in seen_params:
                parameters.append(
                    ParameterReference(
                        name=param_name,
                        default_value=None,
                        source="query_reference",
                    )
                )
                seen_params.add(param_name)

        return parameters

    def _has_cte(self, sql: str) -> bool:
        """Check if the SQL contains a WITH clause (CTE).

        How it works:
            Searches for WITH ... AS pattern that indicates a CTE,
            handling cases where SET statements or other commands precede the CTE.
        """
        # Remove leading comments and whitespace
        sql_stripped = sql.strip()
        # Remove single-line comments
        sql_no_comments = re.sub(r"--.*$", "", sql_stripped, flags=re.MULTILINE)
        # Remove multi-line comments
        sql_no_comments = re.sub(r"/\*.*?\*/", "", sql_no_comments, flags=re.DOTALL)
        sql_no_comments = sql_no_comments.strip().upper()

        # Check for CTE pattern: WITH <name> AS (
        # This handles cases where SET statements precede the CTE
        return bool(re.search(r"\bWITH\s+\w+\s+AS\s*\(", sql_no_comments))

    def _extract_columns(
        self, statement: sqlparse.sql.Statement
    ) -> list[ColumnReference]:
        """Extract column references from the SELECT clause."""
        columns: list[ColumnReference] = []

        # Find the SELECT token and then the columns
        in_select = False
        select_tokens: list[Token] = []

        for token in statement.tokens:
            # Skip whitespace
            if token.is_whitespace:
                continue

            # Check for SELECT keyword
            if token.ttype is DML and token.value.upper() == "SELECT":
                in_select = True
                continue

            # Check for DISTINCT keyword after SELECT
            if (
                in_select
                and token.ttype is Keyword
                and token.value.upper() == "DISTINCT"
            ):
                continue

            # End of SELECT clause
            if token.ttype is Keyword and token.value.upper() in (
                "FROM",
                "WHERE",
                "GROUP",
                "HAVING",
                "ORDER",
                "LIMIT",
                "UNION",
                "INTERSECT",
                "EXCEPT",
                "INTO",
            ):
                break

            if in_select:
                select_tokens.append(token)

        # Parse the collected select tokens
        for token in select_tokens:
            columns.extend(self._parse_select_item(token))

        return columns

    def _parse_select_item(self, token: Token) -> list[ColumnReference]:
        """Parse a SELECT item (column, expression, or list)."""
        columns: list[ColumnReference] = []

        if isinstance(token, IdentifierList):
            # Multiple columns: col1, col2, col3
            for item in token.get_identifiers():
                cols = self._parse_single_column(item)
                columns.extend(cols)
        else:
            cols = self._parse_single_column(token)
            columns.extend(cols)

        return columns

    def _parse_single_column(self, token: Token) -> list[ColumnReference]:
        """Parse a single column reference or expression."""
        columns: list[ColumnReference] = []

        if isinstance(token, Identifier):
            col = self._parse_identifier(token)
            if col:
                columns.append(col)
        elif isinstance(token, Function):
            col = self._parse_function(token)
            if col:
                columns.append(col)
        elif token.ttype is Wildcard:
            columns.append(
                ColumnReference(name="*", expression="*", pii_risk=PIIRisk.NONE)
            )
        elif token.ttype in (Name,) or (
            hasattr(token, "ttype")
            and token.ttype is not None
            and "Name" in str(token.ttype)
        ):
            name = str(token.value).strip("`\"'")
            columns.append(
                ColumnReference(
                    name=name,
                    pii_risk=self._assess_pii_risk(name),
                )
            )

        return columns

    def _parse_identifier(self, identifier: Identifier) -> ColumnReference | None:
        """Parse an Identifier token to extract column details.

        How it works:
            1. Check if there's an AS clause to determine alias vs expression
            2. Extract expression from the part before AS (if present)
            3. Handle simple column references (table.column) separately
            4. sqlparse's get_real_name() can be unreliable for expressions,
               so we parse the full string when AS is detected
        """
        full_str = str(identifier).strip()

        # Check for AS clause - look for the LAST AS followed by a valid alias
        # Valid alias: quoted identifier ("name", `name`, 'name') or simple identifier
        # This avoids matching "AS varchar" inside CAST expressions
        # Pattern: greedy match everything, then AS, then alias at end
        as_match = re.match(
            r"(.+)\s+[Aa][Ss]\s+(\"[^\"]+\"|`[^`]+`|'[^']+'|\w+)\s*$",
            full_str,
            re.DOTALL,
        )

        if as_match:
            # There's an explicit AS clause - extract expression and alias
            expression_part = as_match.group(1).strip()
            alias_part = as_match.group(2).strip().strip("`\"'")

            # Check if expression contains a function or is a complex expression
            # Simple column: just a name or table.name (no operators, no parens)
            is_simple_column = re.match(
                r"^[`\"']?[\w]+[`\"']?(\.[`\"']?[\w]+[`\"']?)*$", expression_part
            )

            if is_simple_column:
                # Simple column with alias: column AS alias or table.column AS alias
                source_table = None
                col_name = expression_part.strip("`\"'")

                if "." in expression_part:
                    parts = expression_part.split(".")
                    source_table = parts[0].strip("`\"'")
                    col_name = parts[-1].strip("`\"'")

                return ColumnReference(
                    name=col_name,
                    source_table=source_table,
                    expression=expression_part,  # Include the column reference as expression
                    alias=alias_part,
                    pii_risk=self._assess_pii_risk(alias_part),
                )
            else:
                # Complex expression with alias: SUM(x) AS total, a + b AS result
                return ColumnReference(
                    name=alias_part,
                    source_table=None,
                    expression=expression_part,
                    alias=alias_part,
                    pii_risk=self._assess_pii_risk(alias_part),
                )

        # No AS clause - use sqlparse methods
        real_name = identifier.get_real_name()

        if real_name is None:
            # Fallback for unparseable expressions
            return ColumnReference(
                name=full_str,
                expression=full_str,
                pii_risk=self._assess_pii_risk(full_str),
            )

        # Check for table.column format (parent)
        parent = identifier.get_parent_name()
        source_table = parent if parent and parent != real_name else None

        # Check if this contains a function call or complex expression
        expression = None
        for child in identifier.tokens:
            if isinstance(child, Function):
                expression = str(child)
                break
            if isinstance(child, Parenthesis):
                # Expression like (a + b)
                expression = full_str
                break

        name = real_name.strip("`\"'") if real_name else full_str

        return ColumnReference(
            name=name,
            source_table=source_table,
            expression=expression,
            alias=None,  # No AS clause detected
            pii_risk=self._assess_pii_risk(name),
        )

    def _parse_function(self, func: Function) -> ColumnReference | None:
        """Parse a Function token to extract column details."""
        func_name = func.get_real_name()
        expression = str(func).strip()

        return ColumnReference(
            name=func_name or expression,
            expression=expression,
            pii_risk=PIIRisk.NONE,  # Functions themselves aren't PII
        )

    def _extract_tables(
        self, statement: sqlparse.sql.Statement
    ) -> list[TableReference]:
        """Extract table references from FROM and JOIN clauses."""
        tables: list[TableReference] = []
        in_from = False
        in_group_by = False
        current_join_type: str | None = None

        for token in statement.tokens:
            # Skip whitespace
            if token.is_whitespace:
                continue

            # Check token type for keywords
            if token.ttype is Keyword:
                upper_val = token.value.upper()

                if upper_val == "FROM":
                    in_from = True
                    in_group_by = False
                    continue
                elif "JOIN" in upper_val:
                    in_from = True
                    in_group_by = False
                    # Extract join type (LEFT, RIGHT, INNER, etc.)
                    current_join_type = upper_val.replace("JOIN", "").strip() or "INNER"
                    continue
                elif upper_val in ("WHERE", "HAVING", "ORDER", "LIMIT"):
                    in_from = False
                    in_group_by = False
                    continue
                elif upper_val == "GROUP":
                    in_from = False
                    in_group_by = True
                    continue
                elif upper_val == "ON":
                    # Skip ON conditions
                    continue
                elif upper_val == "BY" and in_group_by:
                    # Skip GROUP BY clause
                    continue

            # Skip if we're in GROUP BY
            if in_group_by:
                continue

            if in_from:
                if isinstance(token, IdentifierList):
                    # Multiple tables: table1, table2
                    for item in token.get_identifiers():
                        if isinstance(item, Identifier):
                            table = self._parse_table_identifier(
                                item, current_join_type
                            )
                            if table:
                                tables.append(table)
                    current_join_type = None
                elif isinstance(token, Identifier):
                    table = self._parse_table_identifier(token, current_join_type)
                    if table:
                        tables.append(table)
                    current_join_type = None
                elif isinstance(token, Parenthesis):
                    # Subquery in FROM clause - skip
                    current_join_type = None
                elif isinstance(token, Comparison):
                    # This is a JOIN condition, skip it
                    pass
                elif isinstance(token, Where):
                    # We've hit the WHERE clause
                    in_from = False

        return tables

    def _parse_table_identifier(
        self, identifier: Identifier, join_type: str | None = None
    ) -> TableReference | None:
        """Parse a table Identifier to extract table details."""
        real_name = identifier.get_real_name()
        alias = identifier.get_alias()

        if real_name is None:
            return None

        # Get the qualified name by walking through the identifier's tokens
        # The real_name gives us the rightmost part (table name)
        # We need to reconstruct the full qualified name (db.schema.table)
        name_parts: list[str] = []
        collecting = True

        for tok in identifier.tokens:
            # Stop collecting when we hit whitespace or AS (alias starts)
            if tok.is_whitespace:
                collecting = False
                continue

            if tok.ttype is Keyword and tok.value.upper() == "AS":
                break

            # If we're still collecting and this is a Name token, add it
            if collecting:
                if tok.ttype in (Name,) or (
                    hasattr(tok, "ttype")
                    and tok.ttype is not None
                    and "Name" in str(tok.ttype)
                ):
                    name_parts.append(str(tok.value).strip("`\"'"))
                elif tok.ttype is sqlparse.tokens.Punctuation and tok.value == ".":
                    continue  # Skip dots, we'll join with them
                # Skip nested Identifiers (those are aliases, not table parts)

        if not name_parts:
            name_parts = [real_name.strip("`\"'")]

        # Parse the qualified name
        full_name = ".".join(name_parts)

        database: str | None = None
        schema_name: str | None = None

        if len(name_parts) == 3:
            database, schema_name, table = name_parts
        elif len(name_parts) == 2:
            schema_name, table = name_parts
            # Use default database if provided
            database = self.default_database
        else:
            table = name_parts[0] if name_parts else real_name.strip("`\"'")
            # Use default database if provided
            database = self.default_database

        # Update the full name to include default database if applicable
        if database and len(name_parts) < 3:
            full_name = f"{database}.{full_name}" if full_name else database

        return TableReference(
            name=full_name,
            alias=alias.strip("`\"'") if alias else None,
            database=database,
            schema_name=schema_name,
            table=table,
            join_type=join_type,
        )

    def _has_aggregation(self, statement: sqlparse.sql.Statement) -> bool:
        """Check if the query contains aggregate functions."""
        sql_upper = str(statement).upper()

        # Check for aggregate functions
        for func in self.AGGREGATE_FUNCTIONS:
            if re.search(rf"\b{func}\s*\(", sql_upper):
                return True

        # Check for GROUP BY clause
        if "GROUP BY" in sql_upper:
            return True

        return False

    def _has_window_functions(self, statement: sqlparse.sql.Statement) -> bool:
        """Check if the query contains window functions."""
        sql_upper = str(statement).upper()

        # Check for OVER clause (definitive indicator of window function)
        if re.search(r"\bOVER\s*\(", sql_upper):
            return True

        return False

    def _has_subquery(self, statement: sqlparse.sql.Statement) -> bool:
        """Check if the query contains subqueries."""

        def check_tokens(tokens: list) -> bool:
            for token in tokens:
                if isinstance(token, Parenthesis):
                    # Check if parenthesis contains SELECT
                    inner_str = str(token).upper()
                    if re.search(r"\bSELECT\b", inner_str):
                        return True
                    # Recursively check nested tokens
                    if hasattr(token, "tokens") and check_tokens(token.tokens):
                        return True
                elif isinstance(token, Where):
                    # Check WHERE clause for subqueries
                    if hasattr(token, "tokens") and check_tokens(token.tokens):
                        return True
                elif hasattr(token, "tokens"):
                    if check_tokens(token.tokens):
                        return True

            return False

        return check_tokens(statement.tokens)

    def _assess_pii_risk(self, column_name: str) -> PIIRisk:
        """Assess PII risk level for a column name.

        Uses word boundary matching to avoid false positives. A keyword matches
        if it appears as a complete word or as a complete segment between
        underscores. For example, 'first_name' matches but 'filename' does not.

        Special case: exact match of 'name' is HIGH risk (customer name).

        Args:
            column_name: The column name to assess.

        Returns:
            PIIRisk level based on keyword matching.
        """
        if not column_name:
            return PIIRisk.NONE

        # Normalize for comparison
        name = column_name if self.pii_config.case_sensitive else column_name.lower()
        name_normalized = name.replace("-", "_").replace(" ", "_")

        # Special case: exact match of "name" is LOW risk (likely customer name)
        if name_normalized == "name":
            return PIIRisk.LOW

        # Split into word segments for boundary matching
        # This ensures 'first_name' matches but 'filename' or 'operator_name' does not
        segments = name_normalized.split("_")

        def keyword_matches(keyword: str) -> bool:
            """Check if keyword matches as a complete word or segment."""
            check = keyword if self.pii_config.case_sensitive else keyword.lower()
            check_normalized = check.replace("-", "_").replace(" ", "_")

            # If keyword contains underscore, check if it exists as consecutive segments
            if "_" in check_normalized:
                check_parts = check_normalized.split("_")
                # Check if check_parts appear consecutively in segments
                for i in range(len(segments) - len(check_parts) + 1):
                    if segments[i : i + len(check_parts)] == check_parts:
                        return True
                return False
            else:
                # Single word keyword - must match a complete segment
                return check_normalized in segments

        # Check high risk keywords
        for keyword in self.pii_config.high_risk_keywords:
            if keyword_matches(keyword):
                return PIIRisk.HIGH

        # Check medium risk keywords
        for keyword in self.pii_config.medium_risk_keywords:
            if keyword_matches(keyword):
                return PIIRisk.MEDIUM

        # Check low risk keywords
        for keyword in self.pii_config.low_risk_keywords:
            if keyword_matches(keyword):
                return PIIRisk.LOW

        return PIIRisk.NONE

    def _identify_pii_columns(self, columns: list[ColumnReference]) -> list[str]:
        """Get list of column names with PII risk."""
        return [col.name for col in columns if col.pii_risk != PIIRisk.NONE]


# =============================================================================
# Configuration Loader
# =============================================================================


def load_pii_config(config_path: Path) -> PIIConfig:
    """Load PII configuration from a YAML file.

    Args:
        config_path: Path to the YAML configuration file.

    Returns:
        PIIConfig loaded from the file.

    Raises:
        FileNotFoundError: If the config file doesn't exist.
        ValueError: If the YAML structure is invalid.
    """
    if not config_path.exists():
        raise FileNotFoundError(f"PII config file not found: {config_path}")

    with config_path.open() as f:
        data = yaml.safe_load(f)

    if data is None:
        return PIIConfig()

    return PIIConfig(**data.get("pii_detection", data))


def format_report_analysis(
    action_code: str,
    query_reference: dict,
    metadata: QueryMetadata,
    domain_code: str | None = None,
    deployment_version: str | None = None,
) -> dict:
    """Format query analysis into the standard report output structure.

    Args:
        action_code: The report action code.
        query_reference: Dictionary containing database_name, query, query_version.
        metadata: The QueryMetadata from analyzing the SQL.
        domain_code: The domain code for the deployment (e.g., 'AZ', 'NJ').
        deployment_version: The deployment version (e.g., '0.0.5').

    Returns:
        Dictionary formatted for YAML output with the standard structure:
        - domain_code
        - deployment_version
        - action_code
        - query_reference
        - query_analysis (parameters, tables, columns, pii_columns)
    """
    # Format parameters as simple list of names
    parameters = [p.name for p in metadata.parameters]

    # Format tables
    tables = [
        {
            "alias": t.alias,
            "database": t.database,
            "name": t.name,
            "schema_name": t.schema_name,
            "table": t.table,
        }
        for t in metadata.tables
    ]

    # Format columns
    columns = [
        {
            "alias": c.alias,
            "expression": c.expression,
            "name": c.name,
        }
        for c in metadata.columns
    ]

    return {
        "domain_code": domain_code,
        "deployment_version": deployment_version,
        "action_code": action_code,
        "query_reference": query_reference,
        "query_analysis": {
            "parameters": parameters,
            "tables": tables,
            "columns": columns,
            "pii_columns": metadata.pii_columns,
        },
    }


# =============================================================================
# CLI Interface
# =============================================================================


@app.command()
def analyze_file(
    sql_file: Annotated[
        Path,
        typer.Argument(help="Path to SQL file to analyze"),
    ],
    pii_config: Annotated[
        Path | None,
        typer.Option(
            "--pii-config",
            "-c",
            help="Path to PII configuration YAML file",
        ),
    ] = None,
    default_database: Annotated[
        str | None,
        typer.Option(
            "--default-database",
            "-d",
            help="Default database name for tables without three-part names",
        ),
    ] = None,
    output_json: Annotated[
        bool,
        typer.Option(
            "--json",
            "-j",
            help="Output results as JSON",
        ),
    ] = False,
) -> dict | None:
    """Analyze a SQL file and extract metadata.

    Args:
        sql_file: Path to the SQL file to analyze.
        pii_config: Optional path to PII configuration YAML file.
        default_database: Default database name for tables without three-part names.
        output_json: Whether to output results as JSON.

    Returns:
        Dictionary containing the query metadata, suitable for YAML/JSON serialization.
    """
    if not sql_file.exists():
        typer.echo(f"Error: File not found: {sql_file}", err=True)
        raise typer.Exit(code=1)

    sql_content = sql_file.read_text()

    # Load PII config if provided
    config = None
    if pii_config:
        try:
            config = load_pii_config(pii_config)
        except FileNotFoundError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e

    analyzer = SQLQueryAnalyzer(pii_config=config, default_database=default_database)
    metadata = analyzer.analyze(sql_content, source_path=str(sql_file))

    if output_json:
        typer.echo(metadata.model_dump_json(indent=2))

    # Return as dict for YAML/JSON serialization (mode="json" ensures enums are strings)
    return metadata.model_dump(mode="json")


@app.command()
def analyze_query(
    query: Annotated[
        str,
        typer.Argument(help="SQL query string to analyze"),
    ],
    pii_config: Annotated[
        Path | None,
        typer.Option(
            "--pii-config",
            "-c",
            help="Path to PII configuration YAML file",
        ),
    ] = None,
    default_database: Annotated[
        str | None,
        typer.Option(
            "--default-database",
            "-d",
            help="Default database name for tables without three-part names",
        ),
    ] = None,
    output_json: Annotated[
        bool,
        typer.Option(
            "--json",
            "-j",
            help="Output results as JSON",
        ),
    ] = False,
) -> dict:
    """Analyze a SQL query string and extract metadata.

    Args:
        query: SQL query string to analyze.
        pii_config: Optional path to PII configuration YAML file.
        default_database: Default database name for tables without three-part names.
        output_json: Whether to output results as JSON.

    Returns:
        Dictionary containing the query metadata, suitable for YAML/JSON serialization.
    """
    # Load PII config if provided
    config = None
    if pii_config:
        try:
            config = load_pii_config(pii_config)
        except FileNotFoundError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e

    analyzer = SQLQueryAnalyzer(pii_config=config, default_database=default_database)
    metadata = analyzer.analyze(query)

    if output_json:
        typer.echo(metadata.model_dump_json(indent=2))
    return metadata.model_dump(mode="json")


@app.command()
def analyze_and_persist(
    directory: Annotated[
        Path,
        typer.Argument(help="Directory containing report analysis YAML files"),
    ],
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            "-n",
            help="Load and validate but don't persist to Snowflake",
        ),
    ] = False,
) -> None:
    """Load report analyses from directory and persist to Snowflake.

    Reads YAML analysis files from the specified directory and persists
    them to the GENERIC_REPORTING.REPORTING.REPORT_QUERY_ANALYSIS table.

    Environment variables are read from memory. Required variables:
        - DOMAIN_CODE (default: 'AZ')
        - VERSION or DEPLOYMENT_VERSION (default: '0.0.5')
        - SNOWFLAKE_PRIVATE_KEY_PASSPHRASE

    Args:
        directory: Directory containing report analysis YAML files.
        dry_run: If True, only validate without persisting.
    """
    from scripts.report_analysis_persistence import (
        load_analyses_from_directory,
        persist_report_analyses,
    )
    from generic_reporting_common.deployment_config import get_deployment_config
    from generic_reporting_common.snowflake_utils import connect_to_sf

    typer.echo(f"Loading analyses from: {directory}")

    analyses = load_analyses_from_directory(directory)
    typer.echo(f"Loaded {len(analyses)} analyses")

    if not analyses:
        typer.echo("No analyses found to persist", err=True)
        raise typer.Exit(code=1)

    if dry_run:
        typer.echo("Dry run mode - skipping persistence")
        for analysis in analyses:
            typer.echo(f"  - {analysis.get('action_code', 'UNKNOWN')}")
        return

    # Get deployment config from environment variables and connect
    config = get_deployment_config()
    session = connect_to_sf(config)

    try:
        count = persist_report_analyses(session, analyses)
        typer.echo(f"Successfully persisted {count} analyses")
    finally:
        session.close()


if __name__ == "__main__":
    app()
