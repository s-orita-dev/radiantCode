import logging
from dataclasses import dataclass
from pathlib import Path

from radiant.config import GuardConfig
from radiant.guard import rules
from radiant.guard.log import record

log = logging.getLogger(__name__)


@dataclass
class Verdict:
    blocked: bool = False
    warnings: tuple[str, ...] = ()


class Guard:
    def __init__(self, config: GuardConfig, log_path: Path | None = None):
        self.config = config
        self.log_path = log_path

    def check(self, calls: list[dict], session: str = "") -> Verdict:
        if self.config.mode == "off":
            return Verdict()
        blocked = False
        warnings = []
        try:
            for call in calls:
                for rule, severity in rules.inspect(
                    call["name"], call["input"], (*rules.DEFAULT_HOSTS, *self.config.allow_hosts)
                ):
                    blocked |= severity == "block" and self.config.mode == "on"
                    warnings.append(f"radiantCode Guard: {rule} ({call['name']})")
                    if self.log_path:
                        record(self.log_path, session, call["name"], rule, call["input"], severity)
        except Exception:
            log.exception("Guard inspection failed; blocking all tools")
            return Verdict(True, ("radiantCode Guard: guard_error",))
        return Verdict(blocked, tuple(warnings))
