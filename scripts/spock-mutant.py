#!/usr/bin/env python3
"""Prove a Spock model with one flip applied, as a negative control for `spock prove`.

    spock-mutant.py <spec.spock> <model> <FLIP> [--timeout SECS]

The spec marks the flip on one line of the model's block with `// flip: <FLIP>`; that line
holds one `= false;`, which becomes `= true;` in a temporary copy. The copy is proved with
`spock prove --no-cache --model <model>` (with `--timeout SECS`, the per-obligation solver timeout,
when given; spock's default is 10 s, which a loaded machine can exceed and grade 15), and spock's output and exit code come back as they
are, as `spock prove` grades them against the model's expectation (0 as expected, 1 an unexpected
answer, 15 incomplete, 150 error; suite/mod.rs `exit_code` in spock 0.18.0). Exit 64 is this tool's own
failure, which no spock exit reads as: the wrong arguments (a `--timeout` without a whole number of seconds, 1 or more, included), a flip marker found other than
once in the model's block, a marked line without exactly one `= false;`, spock not on PATH,
or a spawn that gave no exit status.
"""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

OWN_FAILURE = 64
USAGE = 'usage: spock-mutant.py <spec.spock> <model> <FLIP> [--timeout SECS]'


class MutantError(Exception):
    """A failure of this tool, not a spock result."""


def blank_comments(text: str) -> str:
    """The text with every comment blanked to spaces, newlines kept, so offsets still point into the original."""
    return re.sub(
        r'/\*.*?\*/|//[^\n]*',
        lambda m: re.sub(r'[^\n]', ' ', m.group(0)),
        text,
        flags=re.S,
    )


def model_block(text: str, model: str) -> tuple[int, int]:
    """The offsets of `model <model> { ... }` in the text, comments not read."""
    masked = blank_comments(text)
    header = re.search(rf'^model\s+{re.escape(model)}\s*\{{', masked, re.M)
    if not header:
        raise MutantError(f'spock-mutant: model {model} is not in the spec')
    depth = 0
    for i in range(header.end() - 1, len(masked)):
        if masked[i] == '{':
            depth += 1
        elif masked[i] == '}':
            depth -= 1
            if depth == 0:
                return header.start(), i + 1
    raise MutantError(f'spock-mutant: model {model} has no closing brace')


def flip(text: str, model: str, name: str) -> str:
    """The text with the marked `= false;` of the model set to `= true;`."""
    start, end = model_block(text, model)
    marker = re.compile(rf'//\s*flip:\s*{re.escape(name)}\s*$', re.M)
    blocks = re.sub(
        r'/\*.*?\*/', lambda m: re.sub(r'[^\n]', ' ', m.group(0)), text, flags=re.S
    )
    marks = [m for m in marker.finditer(blocks) if start <= m.start() < end]
    if len(marks) != 1:
        raise MutantError(
            f'spock-mutant: flip {name} is marked {len(marks)} times in model {model}, not once'
        )
    line_start = text.rfind('\n', 0, marks[0].start()) + 1
    line = text[line_start : marks[0].start()]
    if len(re.findall(r'=\s*false\s*;', line)) != 1:
        raise MutantError(
            f'spock-mutant: the line marked {name} has no single `= false;` to flip'
        )
    flipped = re.sub(r'=\s*false\s*;', '= true;', line, count=1)
    return text[:line_start] + flipped + text[marks[0].start() :]


def main(argv: list[str]) -> int:
    timeout = []
    if (
        len(argv) == 5
        and argv[3] == '--timeout'
        and re.fullmatch(r'[1-9][0-9]*', argv[4])
    ):
        timeout = ['--timeout', argv[4]]
        argv = argv[:3]
    if len(argv) != 3:
        print(USAGE, file=sys.stderr)
        return OWN_FAILURE
    spec, model, name = argv
    try:
        mutated = flip(Path(spec).read_text(), model, name)
        if shutil.which('spock') is None:
            raise MutantError('spock-mutant: spock is not on PATH')
    except (MutantError, OSError) as error:
        print(error, file=sys.stderr)
        return OWN_FAILURE
    with tempfile.TemporaryDirectory(prefix='spock-mutant-') as directory:
        copy = Path(directory) / Path(spec).name
        copy.write_text(mutated)
        try:
            run = subprocess.run(
                ['spock', 'prove', '--no-cache', *timeout, '--model', model, str(copy)],
                check=False,
            )
        except OSError as error:
            print(f'spock-mutant: spock did not start ({error})', file=sys.stderr)
            return OWN_FAILURE
    if run.returncode < 0:
        print(
            f'spock-mutant: spock was killed by signal {-run.returncode}',
            file=sys.stderr,
        )
        return OWN_FAILURE
    return run.returncode


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
