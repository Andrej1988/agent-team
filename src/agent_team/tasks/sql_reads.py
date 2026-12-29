"""Does an SQL file only read? For the lead autopilot, which leaves changes to
the database schema to the user (autorelease.py) but need not stop at a query
that checks a result. A list of what is allowed, not of what is forbidden:
whatever this does not know counts as a change."""

from __future__ import annotations

import re

# In this order: a comment sign inside a string is text, a quote inside a comment is not a string.
_TOKEN = re.compile(r"(?P<string>'(?:[^']|'')*')|(?P<comment>--[^\n]*|/\*.*?\*/)|(?P<name>\"[^\"]*\")", re.S)
_START = re.compile(r"(select|with|values|show|explain|begin|start\s+transaction|commit|rollback)\b", re.I)
_CHANGES = re.compile(
    r"\b(insert|update|delete|merge|into|create|alter|drop|truncate|rename|grant|revoke|copy|call|do|execute|prepare|"
    r"refresh|reindex|vacuum|cluster|lock|comment|set|reset|import|attach|detach|pragma|replace\s+into|load|notify|listen)\b", re.I)
_CALLS = frozenset("""
    select from where and or not on in exists any all some as by having when then else case using values union except intersect
    distinct over filter within group join lateral materialized array row interval cast
    numeric decimal varchar char timestamp time
    count sum min max avg stddev variance median percentile_cont percentile_disc mode bool_and bool_or
    round abs floor ceil ceiling trunc mod power sqrt ln log exp sign greatest least coalesce nullif
    length char_length lower upper initcap trim btrim ltrim rtrim replace translate left right lpad rpad repeat reverse
    substring substr position strpos split_part concat concat_ws format starts_with md5
    regexp_match regexp_matches regexp_replace regexp_split_to_array regexp_split_to_table regexp_count regexp_substr regexp_like
    string_agg array_agg array_length array_to_string string_to_array cardinality unnest generate_series
    json_agg jsonb_agg json_build_object jsonb_build_object json_object_agg jsonb_object_agg to_json to_jsonb row_to_json
    jsonb_array_elements json_array_elements jsonb_array_elements_text jsonb_array_length jsonb_each jsonb_each_text jsonb_object_keys
    now date date_trunc date_part extract age to_char to_date to_number to_timestamp make_date
    row_number rank dense_rank ntile lag lead first_value last_value nth_value
""".split())


def only_reads(text: str) -> bool:
    def blank(m: re.Match) -> str:
        return " " if m.group("comment") else " x " if m.group("name") else " '' "
    if re.search(r"\b(e|u&)'", text, re.I):       # strings with escapes end elsewhere than _TOKEN thinks
        return False
    code = _TOKEN.sub(blank, text)
    # \! and \copy of psql, $$ bodies, :variables of psql, an unclosed comment or string
    if re.search(r"[\\$\"]|/\*|\*/|(?<!:):(?!:)", code) or code.replace("''", "").count("'"):
        return False
    statements = [s for s in (part.strip() for part in code.split(";")) if s]
    return bool(statements) and all(
        _START.match(s) and not _CHANGES.search(s)
        and all(f.lower() in _CALLS for f in re.findall(r"([\w.]+)\s*\(", s)) for s in statements)
