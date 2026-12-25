#!/usr/bin/env python3
"""Event-level index over conversations: extract, store and search traceable events."""
import argparse
import datetime as _dt
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from memory_hub.core.hub_core import LOCAL_TZ, fmt_ts
from memory_hub.llm.hub_llm import call_llm, load_llm_env, run_opencode

# Facade: preserves all historical import paths for event_build.*
from memory_hub.events.event_store import (
    EVENT_SYSTEM, _msg_date, conversation_text, seq_to_row, _parse_events, _chunks, _ANSI, call_opencode,
    extract, _event_source, _norm_text, _normalize_kind, _resolve_quote_evidence, _ground_event_time,
    store, ensure_attempts, ensure_event_conv_state, ensure_event_schema, build,
)
from memory_hub.events.event_search import (
    _SEM_CACHE, _SEM_MIN, _semantic_sims, _parse_day, _keywords, _COMPANY_CUES, _NOT_CURRENT_RE,
    _COMPANY_SUFFIXES, _CTX_SKIP, _company_state_terms, _EVENT_CACHE, _load_event_rows, _lexical_probe,
    search_events, main,
)
