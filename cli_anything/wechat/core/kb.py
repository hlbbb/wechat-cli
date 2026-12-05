"""Knowledge base management."""

from __future__ import annotations

from typing import Any

from ..utils import wechat_backend as backend


def list_documents() -> dict[str, Any]:
    """List indexed knowledge base documents."""
    documents = backend.kb_list()
    return {"count": len(documents), "documents": documents}


def add(path: str) -> dict[str, Any]:
    """Add a local file to the knowledge base."""
    return backend.kb_add(path)


def search(query: str) -> dict[str, Any]:
    """Search the knowledge base."""
    return backend.kb_search(query)


def remove(doc_id: str) -> dict[str, Any]:
    """Remove a document via the backend recycle-bin implementation."""
    return backend.kb_remove(doc_id)
