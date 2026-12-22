"""A Claude model an Amp role names by family (`anthropic/opus`) starts on the newest version of it that Amp lists. Only the launch is rewritten:
what the store records keeps the family, so a later start resolves it again. A name with a digit is a pin, and any other provider passes through."""

import json
import subprocess

FLAGS = ('--model', '-m', '--mode')
# The list, read once per process (None: it could not be read), and the lines already said.
_listed = []
_said = set()


def family(model):
    """The Claude family `model` names without a version (`anthropic/opus`, `anthropic/claude-opus`: opus); '' for anything else."""
    provider, _, name = model.partition('/')
    if provider != 'anthropic' or '/' in name or any(c.isdigit() for c in name):
        return ''
    return name.removeprefix('claude-')


def newest(model, listed):
    """The `anthropic/claude-<family>-<numbers>` of `listed` with the highest numbers (an 8-digit date aside), for a `model` that names a
    family; `model` as written for any other, or when none is listed."""
    wanted = family(model)
    if not wanted:
        return model
    prefix = f'anthropic/claude-{wanted}-'
    found = []
    for name in listed:
        if not name.startswith(prefix):
            continue
        words = name.removeprefix(prefix).split('-')
        if all(word.isdecimal() for word in words):
            version = tuple(int(word) for word in words if len(word) != 8)
            # Of two names of one version, the shorter is the one without a date.
            if version:
                found.append((version, -len(name), name))
    return max(found)[2] if found else model


def read_listed():
    """The `provider/name` of every model Amp lists, or None when the list cannot be read."""
    # Imported here: the multiplexers import this module, and these two import them.
    from .agents import timeout_s
    from .prime import with_timeout

    r = with_timeout(
        timeout_s(),
        ['amp', 'plugins', 'show-agent-options', '--json'],
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if r.returncode != 0:
        return None
    try:
        models = json.loads(r.stdout)['models']
        return [f'{m["provider"]}/{m["name"]}' for m in models]
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def say(line):
    """Once per command, on stdout: a preflight's stderr is captured and shown only when it fails."""
    if line not in _said:
        _said.add(line)
        print(line, flush=True)


def resolve(model):
    if not family(model):
        return model
    if not _listed:
        _listed.append(read_listed())
    listed = _listed[0]
    if listed is None:
        say(f'warn: amp: the model list cannot be read; {model} starts as written')
        return model
    found = newest(model, listed)
    if found == model:
        say(f'warn: amp: no listed model matches {model}; it starts as written')
    else:
        say(f'amp: {model} starts {found}')
    return found


def newest_args(args):
    """`args` of an Amp launch with each family name that --model, -m or --mode chooses made the newest listed model."""
    out, take = [], False
    for arg in args:
        flag, equals, value = arg.partition('=')
        if take:
            arg, take = resolve(arg), False
        elif arg in FLAGS:
            take = True
        elif equals and flag in FLAGS:
            arg = f'{flag}={resolve(value)}'
        out.append(arg)
    return out
