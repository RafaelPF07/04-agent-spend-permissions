"""Global and per-agent kill switches. PLUMBING (implemented).

Global ON: every agent payment is denied, no exceptions, until an owner turns it off.
Agent frozen: that agent's new payments are denied. Neither switch touches holds that already
exist: the agent can still capture them, and the owner can void them one by one.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from agentspend.db import Agent, SettingRow

GLOBAL_KEY = "kill_switch_global"


def is_global_on(session: Session) -> bool:
    row = session.get(SettingRow, GLOBAL_KEY)
    return row is not None and row.value == "on"


def set_global(session: Session, on: bool) -> None:
    row = session.get(SettingRow, GLOBAL_KEY)
    value = "on" if on else "off"
    if row is None:
        session.add(SettingRow(key=GLOBAL_KEY, value=value))
    else:
        row.value = value
    session.flush()


def set_agent_frozen(session: Session, agent_id: str, frozen: bool) -> bool:
    """Return False if the agent does not exist."""
    agent = session.get(Agent, agent_id)
    if agent is None:
        return False
    agent.frozen = frozen
    session.flush()
    return True


def is_blocked(session: Session, agent: Agent) -> bool:
    """True if either switch blocks this agent."""
    return agent.frozen or is_global_on(session)
