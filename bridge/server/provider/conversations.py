"""Map client conversation identities to stable, separate school conversations."""
import hashlib
import uuid


def client_session_key(body, headers):
    metadata = body.get("metadata")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    candidates = (headers.get("X-SchoolAPI-Session-ID"),
                  metadata.get("schoolapi_session_id"), metadata.get("session_id"),
                  body.get("prompt_cache_key"), headers.get("X-Session-ID"), headers.get("Session-ID"))
    for value in candidates:
        if value is not None:
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError("Client session ID must be a nonempty string of at most 256 characters")
            return value
    return None


def school_chat_group(session_key=None, previous_group=None, *, checkpoint=None):
    if session_key is not None:
        identity = "schoolapi:session:v1\0" + session_key
        if checkpoint is not None:
            session_digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()
            checkpoint_digest = hashlib.sha256(checkpoint.encode("utf-8")).hexdigest()
            identity = f"schoolapi:compacted-session:v1\0{session_digest}\0{checkpoint_digest}"
        group = "CG" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:22]
        if previous_group is not None and previous_group != group:
            raise ValueError("previous_response_id belongs to a different client session")
        return group
    return previous_group or "CG" + uuid.uuid4().hex[:22]
