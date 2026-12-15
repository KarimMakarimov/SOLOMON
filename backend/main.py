
from openai import OpenAI
from database import get_connection


# Local Qwen3 connection
client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="local"
)

SYSTEM_MESSAGE = {
    "role": "system",
    "content": (
        "You are JARVIS, a helpful local AI assistant. "
        "Answer clearly, accurately and naturally. "
        "Use the conversation history to understand context."
    )
}


def create_conversation():
    """Create a new conversation and return its database ID."""
    with get_connection() as connection:
        row = connection.execute("""
            INSERT INTO conversations (title)
            VALUES ('New conversation')
            RETURNING id
        """).fetchone()

    return row[0]


def load_latest_conversation():
    """Load the latest conversation and its last 10 messages."""
    with get_connection() as connection:

        conversation = connection.execute("""
            SELECT id, title
            FROM conversations
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
        """).fetchone()

        if conversation is None:
            conversation_id = create_conversation()
            return conversation_id, []

        conversation_id = conversation[0]

        rows = connection.execute("""
            SELECT role, content
            FROM messages
            WHERE conversation_id = %s
            ORDER BY created_at DESC, id DESC
            LIMIT 10
        """, (conversation_id,)).fetchall()

    history = [
        {"role": role, "content": content}
        for role, content in reversed(rows)
    ]

    return conversation_id, history


def save_exchange(conversation_id, user_input, assistant_reply):
    """Save a complete user-assistant exchange."""
    with get_connection() as connection:

        connection.execute("""
            INSERT INTO messages (conversation_id, role, content)
            VALUES
                (%s, 'user', %s),
                (%s, 'assistant', %s)
        """, (
            conversation_id, user_input,
            conversation_id, assistant_reply
        ))

        connection.execute("""
            UPDATE conversations
            SET title = CASE
                WHEN title = 'New conversation'
                THEN LEFT(%s, 80)
                ELSE title
            END,
            updated_at = NOW()
            WHERE id = %s
        """, (user_input, conversation_id))


def main():
    print("=" * 45)
    print("JARVIS - Local AI Assistant")
    print("Commands: /new | /exit")
    print("=" * 45)

    try:
        conversation_id, history = load_latest_conversation()

        messages = [SYSTEM_MESSAGE] + history

        print(f"\nConversation ID: {conversation_id}")
        print(f"Restored messages: {len(history)}")
        print("\nJARVIS is ready!")

    except Exception as error:
        print(f"Database initialization failed: {error}")
        return

    while True:
        try:
            user_input = input("\nYou: ").strip()

            if not user_input:
                continue

            if user_input.lower() == "/exit":
                print("\nJARVIS: Goodbye!")
                break

            if user_input.lower() == "/new":
                conversation_id = create_conversation()
                messages = [SYSTEM_MESSAGE]

                print(f"\nJARVIS: New conversation created. ID: {conversation_id}")
                continue

            messages.append({
                "role": "user",
                "content": user_input
            })

            try:
                response = client.chat.completions.create(
                    model="local-model",
                    messages=messages,
                    temperature=0.7
                )

                assistant_reply = (
                    response.choices[0].message.content or ""
                )

                # Save both messages to PostgreSQL
                save_exchange(
                    conversation_id,
                    user_input,
                    assistant_reply
                )

                messages.append({
                    "role": "assistant",
                    "content": assistant_reply
                })

                print(f"\nJARVIS: {assistant_reply}")

            except Exception as error:
                # Remove the unsaved user message from memory
                messages.pop()
                print(f"\nError: {error}")

        except (KeyboardInterrupt, EOFError):
            print("\n\nJARVIS: Goodbye!")
            break


if __name__ == "__main__":
    main()

