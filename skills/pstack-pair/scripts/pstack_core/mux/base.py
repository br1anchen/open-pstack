"""The terminal multiplexer the roles run in, as one interface: panes to split, read, type into and close, and the agents started in them, each by
name, with a status. A backend implements it on its own program; nothing outside mux/ names one."""

import re
import subprocess
from dataclasses import dataclass

# Where a call's output goes: captured (PIPE), dropped (DEVNULL), stderr merged into stdout (MERGED) or left on the terminal (None).
DEVNULL, PIPE, MERGED = subprocess.DEVNULL, subprocess.PIPE, subprocess.STDOUT

# An agent's folder-trust dialog, as its screen shows it (whitespace folded to single spaces).
TRUST_RE = re.compile(
    'trust this folder|project you created or one you trust|do you trust the (files|contents)',
    re.IGNORECASE,
)

# pstack's words for why an agent call failed; a backend names its own failures with these.
TIMEOUT = 'timeout'
STALLED = 'agent_prompt_stalled'
PANE_BUSY = 'agent_pane_busy'
NOT_READY = 'agent_not_ready'


@dataclass
class Reply:
    """One call's outcome: its exit status, its stdout and stderr as captured (None when not captured), `error` (one of the words above, the
    backend's own code, or its `failure` word when it named none; '' on success) and `status`, the agent status the reply carries ('' when none)."""

    code: int
    out: str | None = ''
    err: str | None = ''
    error: str = ''
    status: str = ''

    @property
    def ok(self):
        return self.code == 0


@dataclass(frozen=True)
class Agent:
    """An agent the multiplexer knows by name: its kind, status (idle, working, blocked, done or unknown), the pane it runs in, its working
    directory, and its session ({'kind': 'path' or 'id', 'value': ...}, or None) as the backend tracks them. Missing facts are ''."""

    name: str
    kind: str
    status: str
    pane: str
    cwd: str
    session: dict | None


@dataclass(frozen=True)
class ThreadRow:
    """One thread a store named: its `role`, its own `state` ('in use' for a live role's) and `why`, the reason it must not be archived ('' when
    it may be; 'in use by NAME' when a live role holds it)."""

    thread: str
    role: str
    state: str
    why: str

    @property
    def in_use(self):
        return self.why.startswith('in use')

    @property
    def archivable(self):
        return not self.why


@dataclass(frozen=True)
class Process:
    """The processes of a pane: its shell's pid, the foreground process group, and the pids in the foreground, as the backend reports them
    (unchecked); a fact the backend lacks is None."""

    shell_pid: object
    foreground_group: object
    foreground_pids: tuple | None


@dataclass(frozen=True)
class Usage:
    """A thread's use over its lifetime: `cost` in dollars the backend bills (a model run on the user's own subscription adds nothing to it), and the
    model's output tokens and requests, which count either way."""

    cost: float | None = None
    output_tokens: int | None = None
    requests: int | None = None


class Mux:
    """What pstack asks of a multiplexer. `program` is the command on PATH, `label` its name in prose, `failure` the error word of a call
    that failed without naming why `pane_var` the variable that names the calling pane and `inside`
    how a process tells it runs inside the multiplexer. Every method makes the same backend calls each time, in the same order."""

    program = ''
    label = ''
    failure = ''
    pane_var = ''
    inside = ''
    # Whether Agent.session is ever set: a Prime role is cleaned up through the daemon session it names, so it needs a backend that tracks one.
    tracks_sessions = True
    # Whether a new master can start in a pane of its own (a master rotation); False when the master is the one session itself.
    starts_master = True
    # Whether a call may wait in this process for an agent to act; False when the agents run only after the command returns.
    waits = True
    # Whether a message sent to an agent in a turn waits behind that turn and is then read, so a brief can follow a bootstrap at once.
    queues_messages = False
    # Whether a new master starts as a thread of its own (new_master, launch_master, hand_over) when starts_master is False.
    master_threads = False
    # What spawn says when a bootstrap prompt was handed off and nothing waited for it (waits is False).
    handoff_next = ''
    # Whether a sidekick may keep its session across routine units in one area (rotate_if_due): where a fresh session costs minutes.
    reuses_sessions = False
    # Whether this backend's roles are threads the master archives (a sweep then ends its command with one summary line).
    archives_threads = False
    # Whether a message to an agent in the middle of a turn reaches it between tool calls (a steer) rather than after the turn.
    steers_running = True
    # Whether a steer for an agent in a turn is relayed by the master (relay), because a message to it would only queue behind the turn.
    relays = False
    # Whether the backend launches the agent's own CLI with the start arguments (a claude then takes a Claude model id, not a provider/model).
    launches_cli = False
    # Whether an agent's thread starts on its first prompt, so a send to a role with no thread would start one.
    starts_on_prompt = False
    # Whether each role keeps its own copy of the store in an orb of its own, so a file it writes for the master reaches it only inside a message
    # (notify always sends it, whatever the master is doing, and a wait owner's pid in a synced store belongs to another machine).
    remote_roles = False
    # The thread the last prompt left alone because the same message was still pending there; '' when it sent.
    skipped = ''

    def sent_to_master(self, skill, path, since=0):
        """When a message announcing the file `path` reached the master's own thread at or after the epoch `since` ('an unknown time' when the thread
        does not date it) while the master's store lacks that file, or holds it with other content than the message quoted; None when none did, and
        where roles do not message the master."""
        return None

    def file_line(self, store, path):
        """The line a role prints last when it sends the master a verdict or advice, from which the master can take the file before the message
        that carries it arrives (pull_sent); '' where roles share the store."""
        return ''

    def pull_sent(self, store, name):
        """The store-relative paths of the verdicts and advice the role `name` sent the master, which this store lacked and now holds; none where
        roles share the store."""
        return []

    def unrecorded_step(self, name):
        """The commit (short) whose `kitchen.sh step` the role last left with its gates still running, when its thread shows nothing after that;
        '' when it did not, and where roles do not run as threads."""
        return ''

    def follow_master(self, name):
        """The thread the master `name` handed the run to, when its own thread says it handed over, recorded as that name's; '' when it did not."""
        return ''

    def thread_rows(self, store, retired_only=False):
        """The ThreadRow of each thread the store named, on the master's own thread (only the ones it retired and has not archived with
        retired_only); none where roles are not threads or this is not the master."""
        return []

    def retire(self, thread, name, store=''):
        """Records that the thread of the role `name` of the run `store` (by default, the one its entry last worked for) is no longer used, so that
        run's sweep archives it once that is safe."""

    def register(self, thread, role, store):
        """Records a thread the kitchen did not start (a helper the master created) as a thread of the run `store` with `role`, so the run's sweep
        archives it once that is safe; whether anything was recorded."""
        return False

    def discover(self, store):
        """Records the unarchived threads that name the run `store` (a store started on an older build never recorded them): [(thread, role)] of
        the ones newly recorded."""
        return []

    def archive(self, row):
        """Archives the thread of `row` and records it as gone; whether it was archived."""
        return False

    def relay(self, name, text, store, steer=''):
        """(record, how) of the relay of text to the agent `name` for the master to send, (None, '') where there is none, ({'size': bytes}, 'too-large') when the bundle is over what the master can upload."""
        return None, ''

    def context_used(self, name):
        """The share of its context window the agent `name` has used (0 to 1; 1 once it compacted), or None when the backend cannot say."""
        return None

    def context(self, name):
        """(context_used, compacted) of the agent `name` from one observation: what context_used says, and whether it has compacted (False when the
        backend cannot say). A decision that needs both reads them here, so the two come from the same moment."""
        return self.context_used(name), False

    def mode_reads_skill_file(self, mode):
        """Whether an agent on this mode (an Amp --mode or -m value) may not load a skill by name."""
        return False

    def reads_skill_file(self, name):
        """Whether the agent `name` may not load a skill by name and is told to read its file (an Amp thread that runs Claude Code)."""
        return False

    def compactions(self, name):
        """How many times the agent `name`'s conversation compacted, or None when the backend cannot say."""
        return None

    def role_thread(self, name):
        """The thread the agent `name` runs in, '' where roles are not threads of their own."""
        return ''

    def own_thread(self):
        """The thread this process runs in, '' where agents are not threads."""
        return ''

    def thread_pane(self, thread):
        """The pane that always means `thread` in every orb (a master's), '' where agents are not threads."""
        return ''

    def thread_of_pane(self, pane):
        """The thread a pane named by thread_pane stands for, '' for any other pane."""
        return ''

    def thread_usage(self, thread):
        """What the thread has used so far, each part None where the backend cannot say."""
        return Usage()

    # The calling pane and where it lives.
    def require(self, what=None):
        """Ends with the caller's message (by default, that the command must run inside the multiplexer) when not inside it."""
        raise NotImplementedError

    def own_pane(self):
        """The pane this process runs in, '' when unknown."""
        raise NotImplementedError

    def location(self):
        """(workspace, tab) ids of the calling pane, '' when unknown."""
        raise NotImplementedError

    def pane_env(self, pane, env):
        """The KEY=VALUE lines every process started in the pane carries, given the caller's environment: how /proc tells the pane's work."""
        raise NotImplementedError

    def outside_env(self):
        """The variables that tell a program started from here it runs outside the multiplexer (a one-shot agent preflight, whose agent
        would otherwise report its state to it)."""
        raise NotImplementedError

    # Panes.
    def pane_exists(self, pane):
        raise NotImplementedError

    def pane_close(self, pane):
        """Closes the pane; whether it closed."""
        raise NotImplementedError

    def pane_screen(self, pane, lines):
        """(exit code, text) of the pane's last `lines` visible lines."""
        raise NotImplementedError

    def pane_key(self, pane, key):
        """Presses one key (enter, esc, ctrl+d, ...) in the pane; whether it was sent."""
        raise NotImplementedError

    def pane_size(self, pane):
        """(width, height) in cells as the backend reports them (not checked), or None when the pane is not in the layout."""
        raise NotImplementedError

    def split(self, anchor, direction, cwd, env=()):
        """A new pane beside the anchor (direction right or down), not focused, running a shell in cwd with each KEY=VALUE of env; its id, or ''."""
        raise NotImplementedError

    def tab(self, near, label, cwd, env=()):
        """A new tab labelled `label` beside the pane `near`, not focused; the id of its pane, or ''."""
        raise NotImplementedError

    def processes(self, pane):
        """The pane's Process, or None when the backend cannot say."""
        raise NotImplementedError

    # Agents.
    def agent(self, name):
        """The Agent called `name` (a name or a pane id), or None when there is none."""
        raise NotImplementedError

    def screen(self, name, lines):
        """(exit code, text) of the agent's last `lines` visible lines."""
        raise NotImplementedError

    def key(self, name, key, stderr=DEVNULL):
        """Presses one key in the agent's pane; whether it was sent."""
        raise NotImplementedError

    def rename(self, target, name):
        """Names the agent in the pane or of the name `target`; whether it took."""
        raise NotImplementedError

    def start(
        self, name, kind, pane, args, timeout_ms=60000, stdout=DEVNULL, stderr=PIPE
    ):
        """Starts `args` as an agent of `kind` called `name` in the pane and waits up to timeout_ms for it to be ready. A pane still settling
        (PANE_BUSY) is tried again a few times. The Reply of the last try."""
        raise NotImplementedError

    def prompt(
        self,
        name,
        text,
        wait=False,
        until=None,
        timeout_ms=None,
        stdout=PIPE,
        stderr=PIPE,
    ):
        """Types `text` into the agent and submits it; with wait, waits (until a state) up to timeout_ms for its turn to end."""
        raise NotImplementedError

    def wait(self, name, until=(), timeout_ms=None, stdout=PIPE, stderr=PIPE):
        """Waits up to timeout_ms for the agent to be in one of `until` (by default, for its turn to end: idle, done or blocked). Its Reply
        carries the status it ended in."""
        raise NotImplementedError

    def notify(self, title, body):
        """Shows the human a notification; whether it was shown."""
        raise NotImplementedError

    # What a message tells the human to run.
    def inspect_agent(self, name, lines=None):
        raise NotImplementedError

    def inspect_pane(self, pane):
        raise NotImplementedError

    def list_agents(self):
        """The command that lists each agent's pane."""
        raise NotImplementedError

    def list_kinds(self):
        """The command that lists the agent kinds it can start."""
        raise NotImplementedError
