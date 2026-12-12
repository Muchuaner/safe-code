"""Observe usage reported by a locally hosted CloudCLI session."""

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading

from pricing import TOKEN_FIELDS

USAGE_FIELDS = (*TOKEN_FIELDS, 'one_hour_cache_writes')


def unmetered_usage(summary, covered):
    remainder = {field: max(0, summary.get(field, 0) - covered.get(field, 0)) for field in USAGE_FIELDS}
    remainder['one_hour_cache_writes'] = min(remainder['one_hour_cache_writes'], remainder['cache_creation_input_tokens'])
    return remainder


def codex_turn_usage(home, native, model, dispatch_ms, reported):
    """Read only the identified Codex turn. CloudCLI omits cache counts from token_budget."""
    if (not isinstance(native, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', native)
            or dispatch_ms is None):
        return None
    try:
        root = home.resolve() / '.codex/sessions'
        paths = list(root.glob('*/*/*/rollout-*-' + native + '.jsonl'))
        if len(paths) != 1 or paths[0].resolve() != paths[0]:
            return None
        with os.fdopen(os.open(paths[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                return None
            # Large tool results can span megabytes. Never sum an incomplete tail.
            limit = 8 * 1024 * 1024
            stream.seek(max(0, info.st_size - limit))
            tail = stream.read(limit)
        return _codex_counts(tail, model, dispatch_ms, reported)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _codex_counts(tail, model, dispatch_ms, reported):
    turn = context = totals = None
    calls = []
    for line in tail.splitlines():
        if not any(tag in line for tag in (b'"task_started"', b'"turn_context"', b'"token_count"', b'"task_complete"')):
            continue
        row = json.loads(line)
        if row['type'] not in ('event_msg', 'turn_context'):
            continue
        if datetime.fromisoformat(row['timestamp']).timestamp() * 1000 < dispatch_ms:
            continue
        payload = row['payload']
        if row['type'] == 'turn_context':
            if turn and payload.get('turn_id') == turn:
                context = payload.get('model')
            continue
        kind = payload.get('type')
        if kind == 'task_started':
            if turn:
                return None
            turn = payload['turn_id']
        elif turn and kind == 'token_count' and payload.get('info'):
            data = payload['info']
            total = data['total_token_usage']
            current = total['input_tokens'], total['output_tokens']
            if current == totals:  # Rate-limit notifications can repeat the last sample.
                continue
            last = data['last_token_usage']
            raw, output = last['input_tokens'], last['output_tokens']
            read, write = last['cached_input_tokens'], last.get('cache_write_input_tokens', 0)
            if (any(type(n) is not int or not 0 <= n <= 100_000_000 for n in (raw, output, read, write))
                    or any(type(n) is not int or n < 0 for n in current)
                    or read + write > raw or raw > current[0] or output > current[1]
                    or (totals and (totals[0]+raw, totals[1]+output) != current)):
                return None
            # Reasoning tokens are already included in output_tokens.
            calls.append((raw-read-write, output, read, write))
            totals = current
        elif turn and kind == 'task_complete' and payload.get('turn_id') == turn:
            if calls and context == model and (not any(reported) or totals == reported):
                return totals, calls
            return None
    return None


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
        with closing(sqlite3.connect(self.auth_db.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            row = db.execute('''SELECT provider_session_id,jsonl_path FROM sessions
                WHERE session_id=? AND provider='claude' ''', (session,)).fetchone()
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
