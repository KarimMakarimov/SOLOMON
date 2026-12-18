-- Roadmap 5.3: the Agent Router's decision for a task.
-- routing = {"outcome", "agents", "assignments": [{"agent_id", "steps"}], "tools", "tool_agents", "reason"};
-- selected_agent is the agent, or the agents of a workflow joined with '+'.
ALTER TABLE tasks
    ADD COLUMN selected_agent TEXT CHECK (selected_agent IS NULL OR selected_agent ~ '^[a-z][a-z0-9_+]{0,199}$'),
    ADD COLUMN routing JSONB;
