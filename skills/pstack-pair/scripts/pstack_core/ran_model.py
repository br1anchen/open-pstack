"""The label of the model a role's agent ran, read from the agent's own record (a Claude transcript, an Amp thread export). The configured
label (agents.model_label) stays the role's identity; this one is for the metrics, which would otherwise merge every version an alias has named."""

import glob
import json
import os
import re

from .agents import model_label
from .argv import Spec, read
from .mux import amp


def claude_model_ran(session):
    """The model of the last assistant turn in the transcript of the claude session recorded on the role, '' when there is none. Sidechain rows
    are a subagent's, and <synthetic> rows are the harness's own."""
    if not isinstance(session, dict) or session.get('kind') != 'id':
        return ''
    name = session.get('value')
    if not isinstance(name, str) or not name:
        return ''
    base = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
    pattern = os.path.join(
        glob.escape(base), 'projects', '*', f'{glob.escape(name)}.jsonl'
    )
    found = ''
    for path in glob.glob(pattern):
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(row, dict) or row.get('type') != 'assistant':
                    continue
                message = row.get('message')
                if row.get('isSidechain') is True or not isinstance(message, dict):
                    continue
                model = message.get('model')
                if isinstance(model, str) and model and model != '<synthetic>':
                    found = model
    return found


def amp_model_ran(thread):
    """The model of the thread's last message that names one, a bare id with no provider; '' when the export has none."""
    messages = amp.export(thread).get('messages')
    for message in reversed(messages if isinstance(messages, list) else []):
        usage = message.get('usage') if isinstance(message, dict) else None
        model = usage.get('model') if isinstance(usage, dict) else None
        if isinstance(model, str) and model:
            return model
    return ''


def ran_label(kind, args, session=None, thread=''):
    """model_label(kind, args) with the model replaced by the one the agent's record says ran. A chosen model that already names it (with or without
    its date) keeps the configured label, as do a mode, a model set by --features model: and a record that cannot be read. An amp role's --model, -m
    or --mode is a model only as provider/name; its -m and --mode otherwise name a mode."""
    configured = model_label(kind, args)
    try:
        if kind == 'claude':
            reported = claude_model_ran(session)
        elif kind == 'amp' and thread:
            reported = amp_model_ran(thread)
        else:
            reported = ''
    except OSError:
        return configured
    if not reported:
        return configured
    parsed = read(
        list(args),
        Spec(
            valued=('--model', '-m', '--mode', '--features'),
            unknown='collect',
            dangling='drop',
        ),
    )
    features = (parsed.last('--features') or '').split(',')
    if any(item.startswith('model:') for item in features):
        return configured
    model = parsed.last('--model') or parsed.last('-m') or ''
    if kind == 'amp':
        model = model or parsed.last('--mode') or ''
        if model and '/' not in model:
            return configured
    if not model:
        takes_any = kind == 'claude' and not parsed.last('--mode')
        return f'{kind} {reported}' if takes_any else configured
    provider, slash, bare = model.rpartition('/')
    bare = re.sub(r'\[[^\]]*\]$', '', bare)
    if re.fullmatch(rf'{re.escape(bare)}(-\d{{8}})?', reported):
        return configured
    if kind == 'amp' and slash:
        reported = f'{provider}/{reported}'
    return f'{kind} {reported}'
