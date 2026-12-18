"""Persistent conversations: list, create, rename, delete, read messages."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.schemas import RenameChatRequest
from database import get_connection

router = APIRouter()


@router.get("/chats")
def get_chats():
    """Return all persistent conversations."""

    with get_connection() as connection:
        rows = connection.execute(
            """
            SELECT
                id,
                title,
                created_at,
                updated_at
            FROM conversations
            ORDER BY updated_at DESC, id DESC
            """
        ).fetchall()

    return [
        {
            "id": row[0],
            "title": row[1],
            "created_at": row[2],
            "updated_at": row[3],
        }
        for row in rows
    ]


@router.post("/chats")
def create_chat():
    """Create a new persistent conversation."""

    with get_connection() as connection:
        row = connection.execute(
            """
            INSERT INTO conversations (title)
            VALUES ('New conversation')
            RETURNING id, title, created_at, updated_at
            """
        ).fetchone()

    return {
        "id": row[0],
        "title": row[1],
        "created_at": row[2],
        "updated_at": row[3],
    }


@router.patch("/chats/{conversation_id}")
def rename_chat(conversation_id: int, request: RenameChatRequest):
    """Rename an existing conversation."""

    title = request.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Chat title cannot be empty.")

    with get_connection() as connection:
        row = connection.execute(
            """
            UPDATE conversations
            SET title = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING id, title, created_at, updated_at
            """,
            (title, conversation_id),
        ).fetchone()

    if row is None:
        raise HTTPException(status_code=404, detail="Chat not found.")

    return {
        "id": row[0],
        "title": row[1],
        "created_at": row[2],
        "updated_at": row[3],
    }


@router.delete("/chats/{conversation_id}")
def delete_chat(conversation_id: int):
    """Delete a conversation and its related messages."""

    with get_connection() as connection:
        row = connection.execute(
            """
            DELETE FROM conversations
            WHERE id = %s
            RETURNING id
            """,
            (conversation_id,),
        ).fetchone()

    if row is None:
        raise HTTPException(status_code=404, detail="Chat not found.")

    return {
        "status": "deleted",
        "conversation_id": conversation_id,
    }



@router.get("/chats/{conversation_id}/messages")
def get_messages(conversation_id: int):
    """Load all messages from a saved conversation."""

    with get_connection() as connection:
        chat = connection.execute(
            "SELECT id FROM conversations WHERE id = %s",
            (conversation_id,),
        ).fetchone()

        if chat is None:
            raise HTTPException(status_code=404, detail="Chat not found.")

        rows = connection.execute(
            """
            SELECT id, role, content, created_at
            FROM messages
            WHERE conversation_id = %s
            ORDER BY id ASC
            """,
            (conversation_id,),
        ).fetchall()

    return [
        {
            "id": row[0],
            "role": row[1],
            "content": row[2],
            "created_at": row[3],
        }
        for row in rows
    ]
