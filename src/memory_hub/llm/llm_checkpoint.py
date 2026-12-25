# generated submodule
import argparse
import concurrent.futures
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from memory_hub import hub_config
from memory_hub.core import hub_errors
from memory_hub.core.hub_core import LOCAL_TZ, fmt_ts

"""Resumable segment checkpoints for long conversations."""

_CKPT_SQL = """create table if not exists l2_segment_checkpoints(
    cid text not null, seg_idx integer not null, seg_count integer not null,
    seg_hash text not null, notes text not null, model text, at real,
    primary key(cid, seg_idx, seg_hash))"""

def _ckpt_open(db_path):
    con = sqlite3.connect(str(db_path), timeout=60)
    con.execute("pragma busy_timeout=60000")
    con.execute(_CKPT_SQL)
    con.commit()
    return con

def _ckpt_load(con, cid, idx, count, seg_hash):
    try:
        row = con.execute(
            "select notes from l2_segment_checkpoints where cid=? and seg_idx=? and seg_count=? and seg_hash=?",
            (cid, idx, count, seg_hash)).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        notes = json.loads(row[0])
    except Exception:
        return None
    return notes if isinstance(notes, list) else None

def _ckpt_save(con, cid, idx, count, seg_hash, notes, model):
    try:
        con.execute(
            "insert or replace into l2_segment_checkpoints(cid,seg_idx,seg_count,seg_hash,notes,model,at) values(?,?,?,?,?,?,?)",
            (cid, idx, count, seg_hash, json.dumps(notes, ensure_ascii=False), model or "", time.time()))
        con.commit()
    except sqlite3.Error:
        try:
            con.rollback()
        except Exception as e:
            hub_errors.warn("llm.checkpoint_save_rollback", e)

def _ckpt_clear(con, cid):
    try:
        con.execute("delete from l2_segment_checkpoints where cid=?", (cid,))
        con.commit()
    except sqlite3.Error:
        try:
            con.rollback()
        except Exception as e:
            hub_errors.warn("llm.checkpoint_clear_rollback", e)
