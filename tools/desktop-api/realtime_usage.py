"""Observe usage reported by a locally hosted CloudCLI Claude session."""

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import threading

from pricing import TOKEN_FIELDS

USAGE_FIELDS = (*TOKEN_FIELDS, 'one_hour_cache_writes')


def unmetered_usage(summary, covered):
    remainder = {field: max(0, summary.get(field, 0) - covered.get(field, 0)) for field in USAGE_FIELDS}
    remainder['one_hour_cache_writes'] = min(remainder['one_hour_cache_writes'], remainder['cache_creation_input_tokens'])
    return remainder


class RealtimeUsage:
    def __init__(self, registry, key_id, home):
        self.registry = registry
        self.key_id = key_id
        self.auth_db = home / '.local/state/safe-code-cloud/auth.db'
        self.projects = (home / '.claude/projects').resolve()
        self.lock = threading.Lock()
        self.native = None
        self.transcript = None
        self.offsets = {}
        self.unlogged = 0
        self.samples = {}

    def bind(self, session):
        try:
            with closing(sqlite3.connect(self.auth_db.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                row = db.execute('''SELECT provider_session_id,jsonl_path FROM sessions
                    WHERE session_id=? AND provider='claude' ''', (session,)).fetchone()
        except (sqlite3.Error, OSError):
            return
        if row is None or not row[0]:
            return
        native, raw_path = row
        if not re.fullmatch(r'[0-9a-fA-F-]{36}', native):
            return
        # CloudCLI knows the provider UUID as soon as the run starts. Its history
        # index can take several seconds to save the corresponding JSONL path.
        matches = ({Path(raw_path).resolve()} if raw_path else
                   {path.resolve() for path in self.projects.glob('*/' + native + '.jsonl') if path.is_file()})
        matches = {path for path in matches if self.projects in path.parents and path.name == native + '.jsonl'}
        if len(matches) == 1:
            self.native, self.transcript = native, matches.pop()

    def bind_native(self, native):
        """Bind directly to a CLI session UUID (faithful proxy has no CloudCLI auth.db)."""
        if not isinstance(native, str) or not re.fullmatch(r'[0-9a-fA-F-]{36}', native):
            return
        with self.lock:
            if self.transcript is not None:
                return
            matches = {path.resolve() for path in self.projects.glob('*/' + native + '.jsonl') if path.is_file()}
            matches = {path for path in matches if self.projects in path.parents and path.name == native + '.jsonl'}
            if len(matches) == 1:
                self.native, self.transcript = native, matches.pop()

    def poll(self, session, dispatch_ms):
        with self.lock:
            if self.transcript is None:
                self.bind(session)
            if self.transcript is not None:
                files = [self.transcript, *(self.transcript.parent / self.native / 'subagents').glob('agent-*.jsonl')]
                samples = {}
                offsets = {}
                for file in files:
                    if file.is_symlink() or self.transcript.parent not in file.resolve().parents:
                        continue
                    try:
                        source = file.open('rb')
                    except FileNotFoundError:
                        continue
                    with source:
                        info = os.fstat(source.fileno())
                        inode, offset = self.offsets.get(file, (info.st_ino, 0))
                        if info.st_ino == inode and offset <= info.st_size:
                            source.seek(offset)
                        position = source.tell()
                        for _ in range(4096):
                            line = source.readline()
                            if not line.endswith(b'\n'):
                                break
                            position = source.tell()
                            self.collect(line, dispatch_ms, samples)
                        offsets[file] = (info.st_ino, position)
                if samples:
                    self.unlogged += self.registry.record_live_usage(self.key_id, self.native, samples)
                    for receipt, counts in samples.items():
                        previous = self.samples.setdefault(receipt, dict.fromkeys(USAGE_FIELDS, 0))
                        for field, count in counts.items():
                            previous[field] = max(previous[field], count)
                self.offsets.update(offsets)
            return self.registry.balance_exhausted(self.key_id)

    def collect(self, line, dispatch_ms, samples):
        try:
            row = json.loads(line)
            if (not isinstance(row, dict) or row.get('type') != 'assistant'
                    or row.get('sessionId') != self.native or row.get('isApiErrorMessage')):
                return
            if datetime.fromisoformat(row['timestamp']).timestamp() * 1000 < dispatch_ms:
                return
            message = row['message']
            identifier, model, usage = message['id'], message['model'], message['usage']
            if (not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', identifier)
                    or not isinstance(model, str) or not re.fullmatch(r'claude-[a-z0-9.-]{1,80}(?:\[1m\])?', model)
                    or not isinstance(usage, dict)):
                return
            counts = {k: usage.get(k, 0) for k in TOKEN_FIELDS}
            if any(type(value) is not int or not 0 <= value <= 100_000_000 for value in counts.values()):
                return
            if not any(counts.values()):
                return
            cache = usage.get('cache_creation')
            one_hour = cache.get('ephemeral_1h_input_tokens', 0) if isinstance(cache, dict) else 0
            counts['one_hour_cache_writes'] = (min(one_hour, counts['cache_creation_input_tokens'])
                                                if type(one_hour) is int and one_hour >= 0 else 0)
            previous = samples.setdefault((identifier, model), {})
            for field, value in counts.items():
                previous[field] = max(value, previous.get(field, 0))
        except (AttributeError, KeyError, TypeError, ValueError, UnicodeError, OverflowError):
            return

    def billed_pending(self):
        with self.lock:
            return self.unlogged

    def covered_usage(self):
        # The caller holds the lock so the sample and the debited balance agree.
        return {field: sum(counts[field] for counts in self.samples.values()) for field in USAGE_FIELDS}

    def take_settlement(self):
        with self.lock:
            covered = self.covered_usage()
            tokens, self.unlogged = self.unlogged, 0
            return tokens, covered
