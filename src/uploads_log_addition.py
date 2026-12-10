def update_policy(entry_id, policy, path):
    """Set local_policy on one entry. Atomic write (temp file, then rename)."""
    import json, os, tempfile
    if policy not in ("keep", "delete_after_upload"):
        raise LogError("Invalid local policy.")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise LogError("Could not read the upload log.") from None

    def find(node):
        if isinstance(node, dict):
            if entry_id in (node.get("id"), node.get("entry_id")):
                return node
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                hit = find(child)
                if hit is not None:
                    return hit
        return None

    entry = find(data)
    if entry is None:
        raise LogError("No such log entry.")
    entry["local_policy"] = policy
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return entry
