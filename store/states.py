"""The vocabularies of the store, and which states may follow which.

Written out for the same reason as runs.ALLOWED: the interesting bugs in a state
machine are the transitions nobody thought about, such as a refused version
turning up approved. Absent from these tables means it may not happen.
"""

from enum import Enum


class VersionState(str, Enum):
    """Where a study version or a workflow version stands on this node."""

    PENDING = "pending"
    APPROVED = "approved"
    REFUSED = "refused"
    WITHDRAWN = "withdrawn"
    SUPERSEDED = "superseded"


STUDY_ALLOWED = {
    # A version still waiting when a newer one is approved goes with the one it
    # would have replaced: approving it later is refused, so it would wait for
    # ever.
    VersionState.PENDING: {VersionState.APPROVED, VersionState.REFUSED,
                           VersionState.SUPERSEDED},
    VersionState.APPROVED: {VersionState.WITHDRAWN, VersionState.SUPERSEDED},
    VersionState.REFUSED: set(),
    VersionState.WITHDRAWN: set(),
    VersionState.SUPERSEDED: set(),
}

WORKFLOW_ALLOWED = {
    # A workflow still waiting when its study version is replaced or withdrawn
    # goes with it: approvals do not carry over, so nothing would ever decide it.
    VersionState.PENDING: {VersionState.APPROVED, VersionState.REFUSED,
                           VersionState.SUPERSEDED, VersionState.WITHDRAWN},
    VersionState.APPROVED: {VersionState.WITHDRAWN, VersionState.SUPERSEDED},
    VersionState.REFUSED: set(),
    VersionState.WITHDRAWN: set(),
    VersionState.SUPERSEDED: set(),
}


class ResultRecipients(str, Enum):
    """Who a result is encrypted for. Only the member who submitted the request,
    for now; `all_members` waits for ieeta-pt/biochef-coordinator#6."""

    SUBMITTER = "submitter"


class SubjectType(str, Enum):
    STUDY_VERSION = "study_version"
    WORKFLOW_VERSION = "workflow_version"
    REQUEST = "request"
    RUN = "run"
    EGRESS = "egress"
    DATASET_BINDING = "dataset_binding"


class Action(str, Enum):
    APPROVE = "approve"
    REFUSE = "refuse"
    WITHDRAW = "withdraw"
    RELEASE = "release"
    WITHHOLD = "withhold"
    BIND = "bind"
    UNBIND = "unbind"
    CANCEL = "cancel"


class Verdict(str, Enum):
    """What a request got, stored once. A repeat of it is counted, not stored."""
    ACCEPTED = "accepted"
    REFUSED = "refused"


class RefusalCode(str, Enum):
    """The request checks of section 6.3, in the order they run.

    `key_not_listed` is the second way check 1 refuses: the signature is valid,
    and a newer version the node holds no longer lists the member's signing key or
    result key. `study_ended` is the second way check 3 refuses: the version is
    approved here and its `ends_at` has passed. Check 10 refuses in three ways: `token_invalid` when the request's
    token could not be used, `access_revoked` when REMS shows access approved and then
    revoked, and `visa_missing` for everything else.
    """

    BAD_SIGNATURE = "bad_signature"
    KEY_NOT_LISTED = "key_not_listed"
    WRONG_NODE = "wrong_node"
    STUDY_NOT_APPROVED = "study_not_approved"
    STUDY_ENDED = "study_ended"
    WORKFLOW_NOT_APPROVED = "workflow_not_approved"
    DATASET_NOT_IN_STUDY = "dataset_not_in_study"
    EXPIRED = "expired"
    REPLAY = "replay"
    CANNOT_DECRYPT = "cannot_decrypt"
    HASH_MISMATCH = "hash_mismatch"
    TOKEN_INVALID = "token_invalid"
    VISA_MISSING = "visa_missing"
    ACCESS_REVOKED = "access_revoked"
    DATASET_NOT_BOUND = "dataset_not_bound"


class EgressState(str, Enum):
    NOT_READY = "not_ready"
    RULES_PENDING = "rules_pending"
    AWAITING_AIRLOCK = "awaiting_airlock"
    AWAITING_REVIEW = "awaiting_review"
    RELEASED = "released"
    WITHHELD = "withheld"
    SENT = "sent"
    # Released, and given up on: the coordinator canceled the task, refused the
    # result for good, or no new attempt came within the retention time after
    # it let go of one. Nothing more is tried.
    UNDELIVERED = "undelivered"


EGRESS_ALLOWED = {
    EgressState.NOT_READY: {EgressState.RULES_PENDING},
    EgressState.RULES_PENDING: {EgressState.AWAITING_AIRLOCK,
                                EgressState.AWAITING_REVIEW},
    EgressState.AWAITING_AIRLOCK: {EgressState.RELEASED, EgressState.WITHHELD},
    EgressState.AWAITING_REVIEW: {EgressState.RELEASED, EgressState.WITHHELD},
    # Withheld after a release when the files are no longer what was released.
    EgressState.RELEASED: {EgressState.SENT, EgressState.WITHHELD,
                           EgressState.UNDELIVERED},
    EgressState.WITHHELD: set(),
    EgressState.SENT: set(),
    EgressState.UNDELIVERED: set(),
}

class MessageKind(str, Enum):
    """What waits in the outbox for the coordinator."""
    WITHHELD_RESULT = "withheld_result"
    RELEASED_RESULT = "released_result"


EGRESS_FINISHED = frozenset({EgressState.SENT, EgressState.WITHHELD,
                             EgressState.UNDELIVERED})
"""Where the retention clock starts. Before this, outputs are still needed."""

TES_LEASE_SECONDS = 30
"""How long the TES API's place in the database stays its own without a heartbeat. The
listener (tesapi.records) and the Node screen, which says whether one is running,
read the same number."""

TES_STATES = ("QUEUED", "INITIALIZING", "RUNNING", "CANCELING", "COMPLETE",
              "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELED")
"""The states of a TES task, in the order a screen lists them."""

RUN_STATES = frozenset({"QUEUED", "INITIALIZING", "RUNNING", "COMPLETE",
                        "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELING",
                        "CANCELED"})
"""The WES states of section 6.4, as named by runs.RunState."""

CANCELLABLE_RUN_STATES = frozenset({"QUEUED", "INITIALIZING", "RUNNING"})
"""As named by runs.RunState. Strings, so the store need not import the runner."""

BUSY_RUN_STATES = frozenset({"INITIALIZING", "RUNNING", "CANCELING"})
"""A run holding a slot of BIOCHEF_MAX_CONCURRENT_RUNS."""

FAILED_RUN_STATES = frozenset({"EXECUTOR_ERROR", "SYSTEM_ERROR"})
"""A run that ended with an error. One of a request has nothing to send, so it does
not wait for egress: its retention clock starts when it ends."""


class TesState(str, Enum):
    """The states of a TES task (GA4GH TES 1.1), as the TES API keeps them."""
    QUEUED = "QUEUED"
    INITIALIZING = "INITIALIZING"
    RUNNING = "RUNNING"
    CANCELING = "CANCELING"
    COMPLETE = "COMPLETE"
    EXECUTOR_ERROR = "EXECUTOR_ERROR"
    SYSTEM_ERROR = "SYSTEM_ERROR"
    CANCELED = "CANCELED"


class BindingSource(str, Enum):
    CONFIG = "config"
    PAGE = "page"


class TokenState(str, Enum):
    """The node's own LS Login token for a member, in `own` mode (SPEC.md, section 6.8)."""

    NEW = "new"            # exchanged or renewed, kept, its sub not checked yet
    ACTIVE = "active"      # its sub checked, held encrypted to the node
    REJECTED = "rejected"  # LS Login refused it (revoked, or renewed elsewhere), or not hers
    REVOKED = "revoked"    # revoked by the node: past ends_at, ended, or replaced


IDENTITY_EXPIRED = ("The token has expired. Only unexpired tokens are accepted until the "
                    "federation publishes its list of past LS Login keys")
"""A binding token past its hour. The member is not verified, and the version cannot be
approved (SPEC.md 6.2.3, 7.3.5)."""
