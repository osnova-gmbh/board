"""SQLite identities and the display-code adapter used by legacy Board clients."""
from uuid import UUID, uuid4


def identity(value=None) -> str:
    if value is None:
        return str(uuid4())
    parsed = UUID(str(value))
    if parsed.version not in (4, 7) or str(parsed) != value:
        raise ValueError("Invalid thread UUID")
    return str(parsed)


def links(item: dict, aliases: dict[str, str]) -> dict:
    """Translate only typed references. Never rewrite prose, paths or opaque metadata."""
    out = item.copy()
    for key in ("thread", "user_message", "waitingProbe", "reviewOf", "waitingReview", "probeOf", "spawned_by", "parent"):
        if isinstance(item.get(key), str):
            out[key] = aliases.get(item[key], item[key])
    for key in ("threads", "followUpOf", "follow_up_of", "followups", "actions", "conds", "until", "start_when", "waitFor", "startWhen", "parked"):
        value = item.get(key)
        if isinstance(value, dict):
            out[key] = links(value, aliases)
        elif isinstance(value, list):
            out[key] = [links(v, aliases) if isinstance(v, dict) else
                        aliases.get(v, v) if isinstance(v, str) else v for v in value]
    return out
