
import json
import logging
from collections.abc import Generator
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from openai import OpenAI
from pydantic import BaseModel, Field

from database import get_connection


# ============================================================
# CONFIGURATION
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

logger = logging.getLogger("jarvis")

app = FastAPI(
    title="JARVIS API",
    description="Local AI Assistant Backend",
    version="0.2.0",
)

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="local",
    timeout=300.0,
)

SYSTEM_MESSAGE = {
    "role": "system",
    "content": (
        "You are JARVIS, a helpful local AI assistant. "
        "Answer clearly, accurately and naturally. "
        "Use the conversation history to understand context."
    ),
}


# ============================================================
# REQUEST MODELS
# ============================================================

class MessageRequest(BaseModel):
    content: str = Field(
        min_length=1,
        max_length=20000,
    )


class RenameChatRequest(BaseModel):
    title: str = Field(
        min_length=1,
        max_length=80,
    )


class HistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(
        min_length=1,
        max_length=20000,
    )


class TemporaryChatRequest(BaseModel):
    content: str = Field(
        min_length=1,
        max_length=20000,
    )

    history: list[HistoryMessage] = Field(
        default_factory=list,
        max_length=20,
    )


# ============================================================
# COMMON UTILITIES
# ============================================================

def generate_reply(history: list[dict]) -> str:
    """
    Generate a complete response from the local model.
    Used by the non-streaming endpoints.
    """

    try:
        response = client.chat.completions.create(
            model="local-model",
            messages=[SYSTEM_MESSAGE] + history,
            temperature=0.7,
        )

        reply = response.choices[0].message.content

        if not reply:
            raise RuntimeError(
                "The model returned an empty response."
            )

        return reply

    except Exception as error:
        logger.exception("Model generation failed")

        raise HTTPException(
            status_code=502,
            detail="Local model request failed.",
        ) from error


def save_exchange(
    conversation_id: int,
    user_content: str,
    assistant_content: str,
) -> None:
    """
    Save the completed user-assistant exchange.
    """

    with get_connection() as connection:

        connection.execute(
            """
            INSERT INTO messages (
                conversation_id,
                role,
                content
            )
            VALUES
                (%s, 'user', %s),
                (%s, 'assistant', %s)
            """,
            (
                conversation_id,
                user_content,
                conversation_id,
                assistant_content,
            ),
        )

        connection.execute(
            """
            UPDATE conversations
            SET
                title = CASE
                    WHEN title = 'New conversation'
                    THEN LEFT(%s, 80)
                    ELSE title
                END,
                updated_at = NOW()
            WHERE id = %s
            """,
            (user_content, conversation_id),
        )


def make_sse_event(data: dict) -> str:
    """
    Convert a Python dictionary into an SSE event.
    """

    return (
        "data: "
        + json.dumps(data, ensure_ascii=False)
        + "\n\n"
    )


# ============================================================
# STREAMING GENERATOR
# ============================================================

def stream_model_response(
    history: list[dict],
    conversation_id: int | None = None,
    user_content: str | None = None,
) -> Generator[str, None, None]:
    """
    Generate a model response progressively.

    Each text fragment is sent immediately to Flutter.

    Persistent conversations are saved only after
    generation completes successfully.

    Temporary conversations are never saved.
    """

    generated_parts = []
    stream = None

    try:
        logger.info("Starting model streaming")

        stream = client.chat.completions.create(
            model="local-model",
            messages=[SYSTEM_MESSAGE] + history,
            temperature=0.7,
            stream=True,
        )

        # Receive text fragments from llama.cpp.
        for chunk in stream:

            if not chunk.choices:
                continue

            token = chunk.choices[0].delta.content

            if token:
                generated_parts.append(token)

                yield make_sse_event({
                    "token": token,
                })

        # Combine the complete generated response.
        reply = "".join(generated_parts)

        if not reply:
            raise RuntimeError(
                "The model returned an empty response."
            )

        # Save persistent conversations only.
        if conversation_id is not None:

            if user_content is None:
                raise RuntimeError(
                    "Missing user message for database saving."
                )

            save_exchange(
                conversation_id=conversation_id,
                user_content=user_content,
                assistant_content=reply,
            )

            logger.info(
                "Conversation %s saved",
                conversation_id,
            )

        logger.info("Model streaming completed")

        yield make_sse_event({
            "done": True,
        })

    except GeneratorExit:
        logger.info("Client disconnected from streaming")
        raise

    except Exception:
        logger.exception("Streaming failed")

        yield make_sse_event({
            "error": (
                "Model generation or database saving failed."
            ),
        })

    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                logger.warning(
                    "Could not close model stream"
                )


# ============================================================
# HEALTH CHECK
# ============================================================

@app.get("/health")
def health():
    """
    Verify that FastAPI and PostgreSQL are available.
    """

    try:
        with get_connection() as connection:
            connection.execute("SELECT 1")

        return {
            "status": "ok",
            "database": "connected",
            "application": "JARVIS",
        }

    except Exception as error:
        logger.exception("Database health check failed")

        raise HTTPException(
            status_code=503,
            detail="Database connection failed.",
        ) from error


# ============================================================
# CHAT MANAGEMENT
# ============================================================

@app.get("/chats")
def get_chats():
    """
    Return all persistent conversations.
    """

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


@app.post("/chats")
def create_chat():
    """
    Create a new persistent conversation.
    """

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


@app.patch("/chats/{conversation_id}")
def rename_chat(
    conversation_id: int,
    request: RenameChatRequest,
):
    """
    Rename an existing conversation.
    """

    title = request.title.strip()

    if not title:
        raise HTTPException(
            status_code=400,
            detail="Chat title cannot be empty.",
        )

    with get_connection() as connection:

        row = connection.execute(
            """
            UPDATE conversations
            SET
                title = %s,
                updated_at = NOW()
            WHERE id = %s
            RETURNING id, title, created_at, updated_at
            """,
            (title, conversation_id),
        ).fetchone()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Chat not found.",
        )

    return {
        "id": row[0],
        "title": row[1],
        "created_at": row[2],
        "updated_at": row[3],
    }


@app.delete("/chats/{conversation_id}")
def delete_chat(conversation_id: int):
    """
    Delete a conversation.

    Related messages are deleted automatically
    through ON DELETE CASCADE.
    """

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
        raise HTTPException(
            status_code=404,
            detail="Chat not found.",
        )

    return {
        "status": "deleted",
        "conversation_id": conversation_id,
    }


# ============================================================
# MESSAGE HISTORY
# ============================================================

@app.get("/chats/{conversation_id}/messages")
def get_messages(conversation_id: int):
    """
    Load all messages from a saved conversation.
    """

    with get_connection() as connection:

        chat = connection.execute(
            """
            SELECT id
            FROM conversations
            WHERE id = %s
            """,
            (conversation_id,),
        ).fetchone()

        if chat is None:
            raise HTTPException(
                status_code=404,
                detail="Chat not found.",
            )

        rows = connection.execute(
            """
            SELECT
                id,
                role,
                content,
                created_at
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


# ============================================================
# NON-STREAMING PERSISTENT CHAT
# ============================================================

@app.post("/chats/{conversation_id}/messages")
def send_message(
    conversation_id: int,
    request: MessageRequest,
):
    """
    Send a message and wait for a complete response.
    """

    content = request.content.strip()

    if not content:
        raise HTTPException(
            status_code=400,
            detail="Message cannot be empty.",
        )

    with get_connection() as connection:

        chat = connection.execute(
            """
            SELECT id
            FROM conversations
            WHERE id = %s
            """,
            (conversation_id,),
        ).fetchone()

        if chat is None:
            raise HTTPException(
                status_code=404,
                detail="Chat not found.",
            )

        rows = connection.execute(
            """
            SELECT role, content
            FROM (
                SELECT id, role, content
                FROM messages
                WHERE conversation_id = %s
                ORDER BY id DESC
                LIMIT 20
            ) AS recent_messages
            ORDER BY id ASC
            """,
            (conversation_id,),
        ).fetchall()

    history = [
        {
            "role": row[0],
            "content": row[1],
        }
        for row in rows
    ]

    history.append({
        "role": "user",
        "content": content,
    })

    reply = generate_reply(history)

    save_exchange(
        conversation_id,
        content,
        reply,
    )

    return {
        "conversation_id": conversation_id,
        "user_message": content,
        "assistant_message": reply,
    }


# ============================================================
# STREAMING PERSISTENT CHAT
# ============================================================

@app.post("/chats/{conversation_id}/messages/stream")
def stream_persistent_message(
    conversation_id: int,
    request: MessageRequest,
):
    """
    Stream a response for a persistent conversation.

    The completed exchange is saved to PostgreSQL.
    """

    content = request.content.strip()

    if not content:
        raise HTTPException(
            status_code=400,
            detail="Message cannot be empty.",
        )

    with get_connection() as connection:

        chat = connection.execute(
            """
            SELECT id
            FROM conversations
            WHERE id = %s
            """,
            (conversation_id,),
        ).fetchone()

        if chat is None:
            raise HTTPException(
                status_code=404,
                detail="Chat not found.",
            )

        rows = connection.execute(
            """
            SELECT role, content
            FROM (
                SELECT id, role, content
                FROM messages
                WHERE conversation_id = %s
                ORDER BY id DESC
                LIMIT 20
            ) AS recent_messages
            ORDER BY id ASC
            """,
            (conversation_id,),
        ).fetchall()

    history = [
        {
            "role": row[0],
            "content": row[1],
        }
        for row in rows
    ]

    history.append({
        "role": "user",
        "content": content,
    })

    return StreamingResponse(
        stream_model_response(
            history=history,
            conversation_id=conversation_id,
            user_content=content,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ============================================================
# NON-STREAMING TEMPORARY CHAT
# ============================================================

@app.post("/temporary-chat")
def temporary_chat(request: TemporaryChatRequest):
    """
    Generate a response without saving anything to PostgreSQL.
    """

    content = request.content.strip()

    if not content:
        raise HTTPException(
            status_code=400,
            detail="Message cannot be empty.",
        )

    history = [
        item.model_dump()
        for item in request.history
    ]

    history.append({
        "role": "user",
        "content": content,
    })

    reply = generate_reply(history)

    return {
        "assistant_message": reply,
    }


# ============================================================
# STREAMING TEMPORARY CHAT
# ============================================================

@app.post("/temporary-chat/stream")
def stream_temporary_message(
    request: TemporaryChatRequest,
):
    """
    Stream a temporary response.

    Nothing is stored in PostgreSQL.
    """

    content = request.content.strip()

    if not content:
        raise HTTPException(
            status_code=400,
            detail="Message cannot be empty.",
        )

    history = [
        item.model_dump()
        for item in request.history
    ]

    history.append({
        "role": "user",
        "content": content,
    })

    return StreamingResponse(
        stream_model_response(
            history=history,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
